"""Contracts for interpreting pre-catalog results. No inference service required."""
import csv
from pathlib import Path
from types import SimpleNamespace as Record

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
    for module, cls in MODULE_REGISTRY.items():
        if module in {r["module"] for r in rows}:
            # Keep duplicate keys: the two replay retry counters have different meanings.
            expected = [(key, unit) for m, key, unit in legacy if m == module]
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
    # Timed origin counts are merged *after* client counters and can overwrite them.
    origin = Record(timing={"origin": "retried"})
    assert ReplayTest._rejected_metrics([origin, origin], rows, [0, 1])["retried_requests"] == 2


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
