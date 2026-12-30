"""Contracts for interpreting pre-catalog results. No inference service required."""
import csv
import json
from pathlib import Path
from types import SimpleNamespace as Record
from unittest.mock import MagicMock

import pytest
from guidellm.schemas.request_stats import GenerativeRequestStats

from bench.bfcl.telemetry import aggregate_metrics
from bench.modules import MODULE_REGISTRY
from bench.modules.perf_guidellm_sweep import _add_request_output_tps
from bench.tests.functional.opencompass import _aggregate_perf, _derive_perf
from bench.tests.functional.replay import ReplayTest


def test_legacy_descriptor_inventory():
    # Older descriptors are display hints. In particular '%' is not the stored scale.
    with Path(__file__).with_name("legacy_metrics.tsv").open() as stream:
        rows = list(csv.DictReader(stream, delimiter="\t"))
    legacy = [(r["module"], r["key"], r["display_unit"]) for r in rows]
    assert all(r["status"] in {"direct", "convert", "diagnostic", "review"}
               and (r["target"] or r["status"] in {"review", "diagnostic"}) for r in rows)
    assert len(legacy) == 448
    assert {r["module"] for r in rows} <= MODULE_REGISTRY.keys()
    for module, cls in MODULE_REGISTRY.items():
        if module in {r["module"] for r in rows}:
            # Preserve both historic retry rows and their positions in the inventory.
            expected = [(key, unit) for m, key, unit in legacy if m == module]
            if module == "replay":
                for key in ("client_retried_requests", "origin_retried_requests"):
                    expected[expected.index(("retried_requests", ""))] = (key, "")
                # Added after the 4ea254d4 inventory. Keep the historical fixture intact.
                expected.insert(expected.index(("total_time_p99_ms", "ms")), ("total_time_p90_ms", "ms"))
            assert expected == [(d.name, d.unit) for d in cls.metrics_descriptors]


def test_request_mean_deployment_rate_and_concurrency_rate_are_distinct():
    # Simultaneous requests: 100 tokens in two seconds and 60 in one.
    rows = [
        dict(status="success", success=True, case_id=i, request_index=0,
             prompt_tokens=350, completion_tokens=n, output_tps=n / t, latency_seconds=t,
             ttft_seconds=0.3, ttft_ms=300.0, total_ms=t * 1000, response_finished=True,
             slot_started_s=0.0, slot_ended_s=t)
        for i, (n, t) in enumerate([(100, 2.0), (60, 1.0)])
    ]
    bfcl = aggregate_metrics(rows, 2.0)
    assert bfcl["output_tokens_per_second"] == 80
    assert bfcl["output_tpm"] == 4800
    assert bfcl["request_output_tps"] == 55
    sweep = {"c2": {"output_tps_mean": 80.0}}
    _add_request_output_tps(sweep)
    assert sweep["c2"]["request_output_tps"] == 40
    perf = _aggregate_perf({"task": {"perf": dict(n_out_tps=2, output_tps_mean=55,
                                                  completion_tokens_total=160, elapsed_s=2)}})
    assert (perf["output_tps"], perf["service_tps"]) == (55, 80)
    replay = ReplayTest._aggregate(Record(fixed_output_lengths=False, resample_seed=0), rows, 2)
    assert replay["output_tps_mean"] == replay["output_tps_avg"] == 55
    assert replay["output_tpm"] == 4800
    assert replay["retried_requests"] == 0
    assert replay["ttft_lt_6k_p90_ms"] == 300
    assert replay["ttft_32k_64k_p90_ms"] is None
    assert "ttft_32k_64k_p99_ms" not in replay
    assert replay["uptime"] == 1.0
    # Production retries are independent of this replay client's requests.
    origin = Record(timing={"origin": "retried"})
    assert ReplayTest._rejected_metrics([origin, origin], rows, [0, 1])["origin_retried_requests"] == 2


def test_agentic_counts_characters_and_excludes_incomplete_queries():
    from bench.tests.d_agentic import _compute_metrics

    row = dict(completed_at=1, success=True, ts_token=[1.0, 2.0], tokens=["la", "test"])
    result = _compute_metrics([
        row, {**row, "completed_at": 5}, dict(completed_at=1, success=False, err_msg="HTTP"),
        dict(completed_at=1, success=False, err_msg="response without valid token"),
    ], deadline=4)
    assert result["incomplete_queries"] == 2
    assert result["total_queries"] == 2
    assert result["uptime"] == 0.5
    assert result["output_cps_mean"] == 6


def test_legacy_judge_denominators_and_skipped_checks(monkeypatch):
    from bench.tests.functional import fixed_request_probe as probe
    from bench.tests.functional.functional_acceptance import FunctionalAcceptanceTest

    args = dict(api_url="http://test", model="mock", api_key="",
                request={"messages": [{"role": "user", "content": "example"}]})
    outcomes = [probe.ChatOutcome(ok=True)]
    monkeypatch.setattr(probe, "_fan_out", lambda *a, **kw: outcomes)
    unjudged = probe.HallucinationProbe(**args, num_requests=1, summarize_context=False).run()
    # Historical reports used 1 for an empty denominator. New results stay missing.
    assert unjudged["judged_requests"] == 0 and unjudged["non_hallucination_rate"] is None
    args["request"]["tools"] = [{"function": {"name": "x"}}]
    outcomes.extend([
        probe.ChatOutcome(ok=True, tool_calls=[dict(name="x", arguments="{}")]),
        probe.ChatOutcome(ok=False),
    ])
    tools = probe.ToolCallProbe(**args, num_requests=3).run()
    assert tools["completed_requests"] == 2 and tools["tool_call_success_rate"] == 1 / 3
    checks = Record(results=[dict(key=s.lower(), status=s) for s in ("PASS", "FAIL", "SKIP")])
    summary = FunctionalAcceptanceTest._summarise(checks)["metrics"]
    assert summary["pass_rate"] == 0.5 and summary["tests_skipped"] == 1
    assert "skip" not in summary


def test_truncation_uses_actual_length_not_finish_reason(tmp_path, monkeypatch):
    from bench.tests.functional import long_output

    session = MagicMock()
    response = session.return_value.__enter__.return_value.post.return_value.__enter__.return_value
    monkeypatch.setattr(long_output.requests, "Session", session)
    test = long_output.LongOutputTest("http://test", "m", "", str(tmp_path), concurrency=1,
                                      output_tokens=100, completion_ratio=0.9)
    for count, reason, truncated in [(100, "length", False), (85, "stop", True)]:
        chunk = dict(usage=dict(completion_tokens=count), choices=[dict(finish_reason=reason)])
        response.iter_lines.return_value = ["data: " + json.dumps(chunk)]
        rows = [{}]
        test._run_one(0, rows)
        assert rows[0]["truncated"] is truncated
    response.raise_for_status.side_effect = long_output.requests.ConnectionError("test")
    test._run_one(0, rows)
    # Both flags are set in the old result. The counters cannot be added.
    assert rows[0]["error"] and rows[0]["truncated"] is True


def test_guidellm_074_includes_prefill_in_tpot():
    timings = Record(request_start=10.0, first_token_iteration=11.0,
                     last_token_iteration=12.0, token_iterations=11)
    req = GenerativeRequestStats.model_construct(
        info=Record(timings=timings), input_metrics=Record(total_tokens=30),
        output_metrics=Record(total_tokens=11),
    )
    perf = _derive_perf({"completion_tokens": 11, "total_ms": 2000, "decode_ms": 1000})
    assert req.time_per_output_token_ms == pytest.approx(2000 / 11)
    assert req.inter_token_latency_ms == perf["tpot_ms"] == 100
    assert _derive_perf({"completion_tokens": 1, "total_ms": 500, "decode_ms": 0})["tpot_ms"] is None
