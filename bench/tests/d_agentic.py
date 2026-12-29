"""
Type D: Agentic multi-turn bench using llm-perf-bench threading engine.

Uses the conversation-directory dataset format (pre-collected multi-turn conversations)
instead of GuideLLM's synthetic request generator.  Each virtual user cycles through
a contiguous shard of pre-baked conversation histories, sending the full message array
(including past assistant turns) on every request — exercising realistic prefill lengths
and KV-cache pressure typical of agentic workloads.

Hyperparameters — all configurable via environment variable:

  Required:
    AGENTIC_TEST_DATASET_PATH   Path to conversation JSON directory.

  Test shape:
    AGENTIC_TEST_MAX_SECONDS    Seconds to run at the concurrency level  (default: 300)
    AGENTIC_TEST_CONCURRENCY    Number of concurrent virtual users       (default: 50)
    AGENTIC_TEST_UPTIME_FLOOR   Min uptime fraction to consider passing  (default: 0.90)

  HTTP / model (constructor args take precedence, then env vars):
    LLM_PERF_BASE_URL           Inference endpoint base URL
    LLM_PERF_MODEL              Model name passed in the payload
    LLM_PERF_API_KEY            Bearer / x-api-key value
    LLM_PERF_MAX_TOKENS_CAP     Cap output tokens; 0 = no cap            (default: 0)
    LLM_PERF_TEMPERATURE        Sampling temperature                     (default: 0.0)
    LLM_PERF_TOP_P              Top-p sampling                           (default: 1.0)
    LLM_PERF_CONNECT_TIMEOUT    HTTP connect timeout in seconds          (default: 10)
    LLM_PERF_READ_TIMEOUT       HTTP read/stream timeout in seconds      (default: 600)

Metrics produced (suffixed _c{concurrency}, plus top-level summary keys):
  ttft_p50_ms / ttft_p99_ms   Time to first streaming event (ms)
  itl_p50_ms  / itl_p99_ms    Inter-streaming-event latency (ms, excl. TTFT)
  output_cps_mean             Output characters per second (decode phase)
  uptime                      Fraction of successful requests
  total_queries / failed_queries

A visible text delta may contain several tokens. Output CPS measures characters
per second. TTFT and ITL refer to text deltas here, not tokenizer boundaries.
"""
from __future__ import annotations

import os
import sys
import time
import threading
from collections import Counter
from functools import partial
from pathlib import Path
from queue import Empty, Queue
from statistics import mean
from traceback import format_exc
from typing import Dict, List

from bench.modules.base import BenchmarkCancelled
from bench.result import TestResult
from bench.tests.base import BaseTest
from utils.api import join_endpoint
from utils.logger import logger

# ---------------------------------------------------------------------------
# Path: make llm-perf-bench importable without installing it as a package
# ---------------------------------------------------------------------------
_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(os.path.dirname(_TESTS_DIR))
_LLM_PERF_DIR = os.path.join(_REPO_ROOT, "bench", "llm-perf-bench")
if _LLM_PERF_DIR not in sys.path:
    sys.path.insert(0, _LLM_PERF_DIR)

import model_query as _mq          # noqa: E402 — after sys.path mutation
from executor import Executor       # noqa: E402
from llm_benchmark import parse_testset  # noqa: E402

# ---------------------------------------------------------------------------
# Module-level hyperparameters
# ---------------------------------------------------------------------------
AGENTIC_TEST_DATASET_PATH = os.getenv("AGENTIC_TEST_DATASET_PATH", "")
AGENTIC_TEST_MAX_SECONDS  = int(os.getenv("AGENTIC_TEST_MAX_SECONDS", "300"))
AGENTIC_TEST_CONCURRENCY  = int(os.getenv("AGENTIC_TEST_CONCURRENCY", "50"))
AGENTIC_TEST_UPTIME_FLOOR = float(os.getenv("AGENTIC_TEST_UPTIME_FLOOR", "0.90"))

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _percentile(values: List[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    idx = min(int(len(s) * p / 100), len(s) - 1)
    return s[idx]


def _split_samples(samples: list, n: int) -> List[list]:
    """Assign every virtual user a contiguous nonempty slice."""
    if n < 1 or len(samples) < n:
        raise ValueError(f"Agentic dataset has {len(samples)} samples for concurrency {n}. "
                         "Supply more samples or reduce concurrency.")
    size, extra = divmod(len(samples), n)
    shards = []
    offset = 0
    for i in range(n):
        end = offset + size + (i < extra)
        shards.append(samples[offset:end])
        offset = end
    return shards


def _compute_metrics(
    records: List[dict], deadline: float = 0.0, *, evidence: dict | None = None,
) -> Dict[str, float]:
    """
    Derive latency / throughput stats from raw Executor query records.

    Three buckets for in-window records:
    - good:       success=True, has tokens  → used for latency/throughput stats
    - errored:    success=False due to HTTP error / timeout / exception
    - incomplete: success=False due to "response without valid token" (stream
                  opened but zero tokens arrived — almost always a deadline
                  cut-off rather than a service fault)
    Post-deadline records are also incomplete regardless of outcome.

    Uptime = 1 - (errored / total)  where total excludes incomplete.
    """
    # Separate by completion time
    if deadline > 0:
        in_window = [r for r in records if r["completed_at"] <= deadline]
        post_deadline = [r for r in records if r["completed_at"] > deadline]
    else:
        in_window = records
        post_deadline = []

    # In-window failures: real errors vs. empty stream (deadline cut-off)
    errored = 0
    empty_resp = 0
    error_counts: Dict[str, int] = {}
    valid: list = []

    for r in in_window:
        if r.get("success"):
            if r.get("ts_token"):
                valid.append(r)
        else:
            err = r.get("err_msg", "")
            if err == "response without valid token":
                empty_resp += 1
            else:
                errored += 1
                err_key = err.split(":")[0].strip() if err else "Unknown"
                error_counts[err_key] = error_counts.get(err_key, 0) + 1

    incomplete = len(post_deadline) + empty_resp
    total = len(valid) + errored

    if error_counts:
        logger.warning("[agentic] Error breakdown: %s", dict(error_counts))
    if empty_resp:
        logger.warning("[agentic] %d empty responses (likely deadline cut-off) counted as incomplete", empty_resp)
    if post_deadline:
        logger.warning("[agentic] %d requests incomplete (received after deadline)", len(post_deadline))

    if evidence is not None:
        evidence.update(has_intervals=False, has_character_rate=False)
    if total == 0:
        return {
            "uptime": 0.0, "total_queries": 0, "errored_queries": 0,
            "incomplete_queries": incomplete,
        }

    good = valid

    ttft_ms: List[float] = []
    itl_ms: List[float] = []
    output_cps: List[float] = []

    for r in good:
        ts = r["ts_token"]
        toks = r["tokens"]
        if not ts:
            continue
        ttft_ms.append(ts[0] * 1000.0)
        # inter-token latencies — decode phase only (exclude TTFT)
        itl_ms.extend((ts[i] - ts[i - 1]) * 1000.0 for i in range(1, len(ts)))
        # output chars/sec over the decode phase
        if len(ts) > 1:
            total_chars = sum(len(t) for t in toks)
            decode_time = ts[-1] - ts[0]
            if decode_time > 0:
                output_cps.append(total_chars / decode_time)

    if evidence is not None:
        evidence.update(has_intervals=bool(itl_ms), has_character_rate=bool(output_cps))

    # Uptime = fraction of requests that completed successfully within time window
    uptime = (total - errored) / total if total > 0 else 0.0

    return {
        "total_queries": total,
        "errored_queries": errored,
        "incomplete_queries": incomplete,
        "uptime": uptime,
        "ttft_p50_ms": _percentile(ttft_ms, 50),
        "ttft_p99_ms": _percentile(ttft_ms, 99),
        "ttft_mean_ms": mean(ttft_ms) if ttft_ms else 0.0,
        "itl_p50_ms": _percentile(itl_ms, 50),
        "itl_p99_ms": _percentile(itl_ms, 99),
        "itl_mean_ms": mean(itl_ms) if itl_ms else 0.0,
        "output_cps_mean": mean(output_cps) if output_cps else 0.0,
    }


# ---------------------------------------------------------------------------
# Test class
# ---------------------------------------------------------------------------

class AgenticBenchTest(BaseTest):
    """
    Type D: agentic multi-turn bench driven by the llm-perf-bench threading engine.

    Spins up CONCURRENCY virtual-user threads, each cycling through a pre-baked
    conversation dataset, for MAX_SECONDS seconds.  Collects per-request timing
    records and computes percentile latency and throughput metrics.
    """

    name = "agentic"

    # Class-level defaults — mirror module-level env vars; override by subclassing.
    DATASET_PATH: str  = AGENTIC_TEST_DATASET_PATH
    MAX_SECONDS: int   = AGENTIC_TEST_MAX_SECONDS
    CONCURRENCY: int   = AGENTIC_TEST_CONCURRENCY
    UPTIME_FLOOR: float = AGENTIC_TEST_UPTIME_FLOOR

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _run_bench(
        self, samples: list, *, evidence: dict, cancel_event=None,
    ) -> Dict[str, float]:
        """Use a private stop event, query target and queue for this run."""
        stop_event = threading.Event()
        target = _mq.QueryTarget(
            messages_url=join_endpoint(self.api_url, "messages"),
            chat_url=join_endpoint(self.api_url, "chat/completions"),
            model=self.model, api_key=self.api_key,
        )
        query = partial(_mq.query_model, target=target, stop_event=stop_event)
        q: Queue = Queue()
        records: List[dict] = []
        shards = _split_samples(samples, self.CONCURRENCY)
        threads = []
        deadline = time.monotonic() + self.MAX_SECONDS
        try:
            for i, shard in enumerate(shards):
                if cancel_event is not None and cancel_event.is_set():
                    raise BenchmarkCancelled()
                t = Executor(
                    f"T-{i:03d}", stop_event, {"mode": "conversation_dir", "samples": shard},
                    q, query=query, cancel_event=cancel_event, deadline=deadline,
                )
                t.start()
                threads.append(t)
            while (remaining := deadline - time.monotonic()) > 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise BenchmarkCancelled()
                try:
                    records.append(q.get(timeout=min(0.1, remaining)))
                except Empty:
                    pass
        finally:
            stop_event.set()
            # One shared drain budget also bounds a group of stalled users.
            drain = time.monotonic() + _mq.CONNECT_TIMEOUT + _mq.READ_TIMEOUT + 1
            for t in threads:
                t.join(timeout=max(0, drain - time.monotonic()))

        if cancel_event is not None and cancel_event.is_set():
            raise BenchmarkCancelled()
        if any(t.is_alive() for t in threads):
            raise RuntimeError("Agentic users still running after the drain timeout")
        while True:
            try:
                records.append(q.get_nowait())
            except Empty:
                break

        counts = Counter(record["tid"] for record in records)
        evidence["nonempty_shards"] = sum(bool(shard) for shard in shards)
        evidence["requests_by_user"] = [counts[f"T-{i:03d}"] for i in range(len(shards))]
        return _compute_metrics(records, deadline, evidence=evidence)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def run(self, cancel_event=None) -> TestResult:
        if cancel_event is not None and cancel_event.is_set():
            raise BenchmarkCancelled()
        if not self.DATASET_PATH:
            return TestResult(
                name=self.name,
                passed=False,
                metrics={},
                error="AGENTIC_TEST_DATASET_PATH is not set — cannot run agentic bench",
            )

        dataset_path = Path(self.DATASET_PATH)
        if not dataset_path.is_dir():
            return TestResult(
                name=self.name,
                passed=False,
                metrics={},
                error=f"Agentic dataset directory not found: {dataset_path}",
            )

        try:
            test_set = parse_testset(dataset_path)
            samples = test_set["samples"]
            logger.info(
                "[%s] dataset=%s  samples=%d  concurrency=%d  duration=%ds",
                self.name, dataset_path, len(samples), self.CONCURRENCY, self.MAX_SECONDS,
            )

            evidence = {}
            m = self._run_bench(samples, evidence=evidence, cancel_event=cancel_event)
            if 0 in evidence["requests_by_user"]:
                return TestResult(
                    name=self.name, passed=False, metrics={"window_evidence": evidence},
                    error="Agentic did not receive a request record from every virtual user",
                )
            conc = self.CONCURRENCY

            # Store per-concurrency metrics (consistent with b_realworld.py _cN convention)
            metrics = {f"{k}_c{conc}": v for k, v in m.items()}
            metrics["window_evidence"] = evidence
            metrics["reported_concurrency"] = conc

            logger.info(
                "[%s] c%d  uptime=%.3f  ttft_p99=%.1fms  itl_p99=%.1fms  cps=%.1f  incomplete=%d",
                self.name, conc,
                m.get("uptime", 0), m.get("ttft_p99_ms", 0),
                m.get("itl_p99_ms", 0), m.get("output_cps_mean", 0),
                m.get("incomplete_queries", 0),
            )

            if m.get("uptime", 0.0) < self.UPTIME_FLOOR:
                logger.warning(
                    "[%s] uptime %.3f is below floor %.2f",
                    self.name, m["uptime"], self.UPTIME_FLOOR,
                )

            # Promote to top-level summary keys
            for stat in ("ttft_p50_ms", "ttft_p99_ms", "ttft_mean_ms",
                         "itl_p50_ms", "itl_p99_ms", "itl_mean_ms",
                         "output_cps_mean", "uptime", "total_queries",
                         "errored_queries", "incomplete_queries"):
                if stat in m:
                    metrics[stat] = m[stat]

            return TestResult(name=self.name, passed=True, metrics=metrics)

        except BenchmarkCancelled:
            raise
        except ValueError as exc:
            return TestResult(name=self.name, passed=False, error=str(exc))
        except Exception:
            err = format_exc()
            logger.error("[%s] failed:\n%s", self.name, err)
            return TestResult(name=self.name, passed=False, metrics={}, error=err)
