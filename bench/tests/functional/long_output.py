"""
Correctness under stress: Long Output / Truncation Detection

Purpose : Verify the service can generate up to 64k tokens without truncation.
Method  : Send `concurrency` streaming requests concurrently (input=50 tokens,
          max_tokens=OUTPUT_TOKENS). The native report counts request errors,
          unknown lengths and short outputs as misses. Both "length" and
          "stop" can meet the target. Only final usage establishes length.

Pass condition: truncation_rate <= TRUNCATION_RATE_THRESHOLD (default 0.0, i.e. none)
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import Counter
from typing import Dict, List, Optional

import requests

from bench.result import TestResult
from bench.tests.base import BaseTest
from utils.api import join_endpoint
from utils.logger import logger

# Module-level fallback defaults, read from env ONCE at import. Used as the
# kwargs defaults on LongOutputTest.__init__ so CLI / short-lived processes
# behave like before. Long-lived workers MUST pass these as constructor args
# — see ReplayTest's docstring for the env-capture trap these defaults exist
# to dodge.
OUTPUT_TOKENS = int(os.getenv("LONG_OUTPUT_TEST_MAX_TOKENS", "65536"))
CONCURRENCY = int(os.getenv("LONG_OUTPUT_TEST_CONCURRENCY", "4"))
COMPLETION_RATIO = float(os.getenv("LONG_OUTPUT_TEST_COMPLETION_RATIO", "0.95"))
# Fraction of requests allowed to be truncated before the test fails
TRUNCATION_RATE_THRESHOLD = float(os.getenv("LONG_OUTPUT_TRUNCATION_THRESHOLD", "0.0"))
REQUEST_TIMEOUT = float(os.getenv("LONG_OUTPUT_TEST_TIMEOUT", "900.0"))

# Short prompt (~50 tokens) that instructs the model to generate maximum output
_LONG_PROMPT = (
    "Please write an extremely long, detailed, comprehensive essay on any topic you choose. "
    "Do not stop until you have produced the maximum possible output length."
)


class LongOutputTest(BaseTest):
    """
    Sends CONCURRENCY streaming requests in parallel and checks each one
    for truncation.  Uses direct HTTP (not GuideLLM) so we can inspect finish_reason
    and per-token streaming events.
    """

    name = "long_output_truncation"

    def __init__(
        self,
        api_url: str,
        model: str,
        api_key: str,
        output_dir: str,
        concurrency: int = CONCURRENCY,
        output_tokens: int = OUTPUT_TOKENS,
        cancel_event=None,
        completion_ratio: float = COMPLETION_RATIO,
        truncation_rate_threshold: float = TRUNCATION_RATE_THRESHOLD,
        request_timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        super().__init__(api_url, model, api_key, output_dir)
        self.concurrency = concurrency
        self.output_tokens = output_tokens
        self.cancel_event = cancel_event
        self.completion_ratio = completion_ratio
        self.truncation_rate_threshold = truncation_rate_threshold
        self.request_timeout = request_timeout

    # ------------------------------------------------------------------
    # Public entry point
    # ------------------------------------------------------------------

    @property
    def _token_threshold(self) -> int:
        return int(self.output_tokens * self.completion_ratio)

    def run(self) -> TestResult:
        # One distinct dict per slot. `[{}] * n` would alias a single dict across
        # all slots; if a worker thread died before its `results[idx] = ...`
        # assignment, the leftover shared dict would silently undercount
        # truncations/errors and let the test pass when it shouldn't.
        results: List[Dict] = [{} for _ in range(self.concurrency)]
        threads = [
            threading.Thread(
                target=self._run_one,
                args=(i, results),
                daemon=True,
            )
            for i in range(self.concurrency)
        ]
        logger.info(
            "[%s] Starting %d concurrent requests (max_tokens=%d)",
            self.name, self.concurrency, self.output_tokens,
        )
        t0 = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            while t.is_alive():
                if self.cancel_event is not None and self.cancel_event.is_set():
                    break
                t.join(timeout=0.5)
            if self.cancel_event is not None and self.cancel_event.is_set():
                # A blocked socket can take until its configured timeout. Bound
                # the cancellation drain once for the group, not once per user.
                drain_deadline = time.monotonic() + 1.0
                for remaining in threads:
                    if remaining.is_alive():
                        remaining.join(timeout=max(0, drain_deadline - time.monotonic()))
                break
        elapsed = time.monotonic() - t0

        # A late thread can still replace its slot after cancellation.
        results = list(results)
        total = len(results)
        interrupted = bool(self.cancel_event is not None and self.cancel_event.is_set())
        errors = sum(1 for r in results if r.get("error"))
        finish_reasons = [r["finish_reason"] for r in results if r.get("finish_reason")]
        reported = [r["reported_tokens"] for r in results if r.get("reported_tokens") is not None]
        threshold = self._token_threshold
        passed_count = sum(count >= threshold for count in reported)
        truncated = total - passed_count
        truncation_rate = truncated / total if total else 1.0
        passed = (not interrupted and len(reported) == total
                  and truncation_rate <= self.truncation_rate_threshold)
        avg_output_tokens = (sum(reported) / len(reported)
                             if reported and len(reported) == total - errors else None)
        issues = Counter()
        for row in results:
            if not row:
                issues["cancel_pending" if interrupted else "unfinished"] += 1
            elif row.get("issue"):
                issues[row["issue"]] += 1
            elif row.get("error"):
                issues["worker_error"] += 1
            elif row.get("reported_tokens") is None:
                issues["missing_final_usage"] += 1
        metrics = {
            "length_evidence": {
                "reported_requests": len(reported),
                "short_requests": sum(count < threshold for count in reported),
                "reported_tokens": sum(reported),
                "token_histogram": dict(Counter(str(n) for n in reported)),
                "issues": dict(issues),
                "interrupted": interrupted,
                "finished_requests": sum(bool(r) for r in results),
            },
            "total_requests": total,
            "truncated_requests": truncated,
            "error_requests": errors,
            "passed_requests": passed_count,
            "truncation_rate": truncation_rate,
            "avg_output_tokens": avg_output_tokens,
            "elapsed_s": elapsed,
            "finish_reason_counts": {
                reason: finish_reasons.count(reason) for reason in set(finish_reasons)
            },
        }

        if not passed:
            logger.warning(
                "[%s] FAILED — truncation_rate=%.1f%% (%d/%d), errors=%d",
                self.name, truncation_rate * 100, truncated, total, errors,
            )
        else:
            logger.info(
                "[%s] PASSED — avg_output_tokens=%.0f, elapsed=%.1fs",
                self.name, avg_output_tokens, elapsed,
            )

        return TestResult(name=self.name, passed=passed, metrics=metrics)

    # ------------------------------------------------------------------
    # Per-request worker
    # ------------------------------------------------------------------

    def _run_one(self, idx: int, results: List[Dict]) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            results[idx] = {"idx": idx, "issue": "canceled", "truncated": True, "passed": False}
            return

        result: Dict = {}
        url = join_endpoint(self.api_url, "chat/completions")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        # min_tokens + ignore_eos force the backend to generate up to max_tokens
        # without stopping on EOS. These are non-standard but widely supported
        # (vLLM, SGLang, etc.) — testing whether the backend accepts them is part
        # of the point of this test.
        payload = {
            "model": self.model,
            "messages": [{"role": "user", "content": _LONG_PROMPT}],
            "max_tokens": self.output_tokens,
            "min_tokens": self.output_tokens,
            "ignore_eos": True,
            "stream": True,
            "stream_options": {"include_usage": True},
        }

        try:
            finish_reason: Optional[str] = None
            reported_tokens: Optional[int] = None

            with requests.Session() as session:
                with session.post(
                    url, json=payload, headers=headers,
                    stream=True, timeout=self.request_timeout,
                ) as resp:
                    resp.raise_for_status()
                    for raw_line in resp.iter_lines():
                        if self.cancel_event is not None and self.cancel_event.is_set():
                            results[idx] = {"idx": idx, "issue": "canceled",
                                            "truncated": True, "passed": False}
                            return
                        if not raw_line:
                            continue
                        line = raw_line.decode("utf-8") if isinstance(raw_line, bytes) else raw_line
                        if not line.startswith("data:"):
                            continue
                        body = line[5:].strip()
                        if body == "[DONE]":
                            break
                        try:
                            chunk = json.loads(body)
                        except json.JSONDecodeError:
                            continue

                        # Continuous usage can include intermediate snapshots. Only
                        # accept usage in the finish frame or a subsequent usage frame.
                        usage = chunk.get("usage")
                        for choice in chunk.get("choices", []):
                            fr = choice.get("finish_reason")
                            if choice.get("delta") or fr:
                                reported_tokens = None
                                finish_reason = fr or None
                        if finish_reason and isinstance(usage, dict) and "completion_tokens" in usage:
                            count = usage["completion_tokens"]
                            reported_tokens = count if type(count) is int and count >= 0 else None

            # Stream chunks do not correspond to tokenizer boundaries. Keep a
            # measured zero distinct from missing final usage, even on a short reply.
            truncated = reported_tokens is None or reported_tokens < self._token_threshold
            result = {
                "idx": idx,
                "finish_reason": finish_reason,
                "output_tokens": reported_tokens,
                "reported_tokens": reported_tokens,
                "truncated": truncated,
                "passed": not truncated,
            }

        except Exception as exc:
            if self.cancel_event is not None and self.cancel_event.is_set():
                issue = "canceled"
            elif isinstance(exc, requests.Timeout):
                issue = "timeout"
            elif isinstance(exc, requests.HTTPError):
                issue = "http"
            elif isinstance(exc, requests.RequestException):
                issue = "transport"
            else:
                issue = "worker_error"
            logger.warning("[%s] request %d failed: %s (%s)",
                           self.name, idx, issue, type(exc).__name__)
            result = {"idx": idx, "error": type(exc).__name__, "issue": issue,
                      "truncated": True, "passed": False}

        results[idx] = result
