"""Capture real search and scan control flow. Only endpoint work is replaced."""

import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api import submissions
from app.core.execution import submitted_modules
from app.db.models import SubmissionStatus, UserRole
from app.queue import jobs
from bench.bfcl.telemetry import aggregate_metrics
from bench.modules import get_module, perf_guidellm_sweep as driver
from bench.modules.base import BenchmarkCancelled, EndpointConfig, ModuleResult
from bench.modules.catalog import build_catalog
from test_execution_snapshot import make_bench, submit
from test_replay_measurement import seal

AUTO = dict(
    search_mode="auto",
    search_max_concurrency=2,
    probe_seconds=5,
    max_seconds=6,
    warmup_seconds=0,
    level_settle_seconds=0,
    level_drain_max_seconds=0,
    slo_min_request_output_tps=1,
)


def guide(level, passed=True):
    return dict(
        input_tps_mean=10 * level,
        output_tps_mean=50 * level,
        total_tps_mean=60 * level,
        request_output_tps=50,
        ttft_p99_ms=100 if passed else 999999,
        tpot_mean_ms=2000 / 11,
        uptime=1.0,
        measured_requests=20,
    )


def bfcl(level):
    rows = [
        {
            "status": "success",
            "request_index": 0,
            "prompt_tokens": 100 * level,
            "completion_tokens": 20 * level,
            "latency_seconds": 0.5,
            "ttft_seconds": 0.4,
            "first_token_seconds": 0.1,
            "cached_input_tokens": 0,
        },
        {"status": "error", "request_index": 1},
    ]
    return {
        **aggregate_metrics(rows, wall_seconds=2),
        "passed_cases_per_hour": 12.5 * level,
        "accuracy": 0.95 if level == 1 else 0.5,
    }


def exercise(
    monkeypatch, tmp_path, name, config, simulate=None, *, only=False, **extra
):
    bench = make_bench((name, config))
    bench.name = "Scan"
    if only:
        bench.measurement_only = True
        bench.modules[0].weight = 0
    elif name == "bfcl_v4":
        bench.modules[0].metric_configs_json = [
            {"key": "accuracy", "role": "redline", "min_val": 0.9},
            {"key": "total_tpm", "role": "score", "formula": "passthrough"},
        ]
    seal(bench)
    sub, runs = submit(monkeypatch, bench, **extra)
    (run,) = runs
    sub.run_attempts = sub._claimed_attempt = 1
    sub.status = SubmissionStatus.RUNNING
    sub.runs = runs
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = run
    session.query.return_value.filter_by.return_value.all.return_value = runs
    for method in (
        "_publish_run_event",
        "_publish_progress_event",
        "_release_dataset_pin",
        "_persist_bfcl_artifacts",
    ):
        monkeypatch.setattr(jobs, method, lambda *args: None)
    monkeypatch.setattr(
        "app.queue.log_capture.checkpoint_worker_log", lambda *args: None
    )
    if name == "bfcl_v4":

        def child(self, endpoint, params, *args, **kwargs):
            try:
                return simulate(params.concurrency)
            except BenchmarkCancelled:
                sub.status = SubmissionStatus.CANCELED
                raise

        monkeypatch.setattr(get_module(name), "_run_single", child)
    elif config.get("search_mode") == "auto":

        def probe(endpoint, params, level, duration, *args, log_tag, **kwargs):
            try:
                return simulate(
                    level, duration, "confirm" if ":confirm_" in log_tag else "probe"
                )
            except BenchmarkCancelled:
                sub.status = SubmissionStatus.CANCELED
                raise

        monkeypatch.setattr(driver, "_run_probe", probe)
    elif simulate is not None:
        monkeypatch.setattr(driver, "run_guidellm_load", simulate)

    jobs._run_module_loop(
        session,
        sub,
        submitted_modules(sub, runs),
        EndpointConfig("http://test", "m"),
        [],
        str(tmp_path),
        threading.Event(),
    )
    repo = MagicMock()
    repo.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(
                unique=lambda: SimpleNamespace(scalar_one_or_none=lambda: sub)
            ),
            SimpleNamespace(scalar_one_or_none=lambda: bench),
        ]
    )
    response = asyncio.run(
        submissions.get_submission(
            sub.id, SimpleNamespace(id=1, role=UserRole.USER), repo
        )
    )
    return response.model_dump(mode="json")


def auto_detail(monkeypatch, tmp_path, mode, *, only=False):
    calls = []

    def probe(c, duration, phase):
        calls.append((c, phase))
        if phase == "confirm":
            if mode == "cancel":
                raise BenchmarkCancelled()
            if mode == "crash" or (mode == "retry" and len(calls) == 3):
                return driver._ProbeOutcome(c, duration, error="crash")
            if mode == "empty":
                return driver._ProbeOutcome(
                    c, duration, level_metrics={"empty_window": 1.0}
                )
        passing = (
            (c == 1 or mode == "round_limit")
            if phase == "probe"
            else mode not in ("miss", "round_limit")
        )
        return driver._ProbeOutcome(c, duration, level_metrics=guide(c, passing))

    if mode == "round_limit":
        monkeypatch.setattr(driver, "_MAX_CONFIRM_ROUNDS", 1)
    # Equal duration caps force the driver to record the actual phase.
    return exercise(
        monkeypatch,
        tmp_path,
        "perf_guidellm_sweep",
        {**AUTO, "max_seconds": 5},
        probe,
        only=only,
    )


@pytest.mark.parametrize(
    "mode,phases,final,report,reason",
    [
        (
            "crash",
            ["probe", "probe", "confirm", "confirm"],
            None,
            1,
            "confirmation_failed",
        ),
        ("retry", ["probe", "probe", "confirm", "confirm"], 4, 4, "converged"),
        ("miss", ["probe", "probe", "confirm"], 3, 3, "converged"),
        ("empty", ["probe", "probe", "confirm"], None, 1, "confirmation_failed"),
        ("cancel", ["probe", "probe", "confirm"], None, None, "canceled"),
        ("round_limit", ["probe", "probe", "confirm"], None, 1, "round_limit"),
    ],
)
def test_auto_trace(monkeypatch, tmp_path, mode, phases, final, report, reason):
    doc = auto_detail(monkeypatch, tmp_path, mode)
    (run,) = doc["runs"]
    assert run["measurement"], run["error"]
    points = run["measurement"]["points"]
    assert [p["phase"] for p in points] == phases
    assert [p["id"] for p in points] == list(range(1, len(phases) + 1))
    assert len({d["random_seed"] for d in run["point_diagnostics"].values()}) == len(
        phases
    )
    assert (run["native_report"] or {}).get("reported_point_id") == report
    assert run["measurement"]["extension"] == {
        "final_confirmation_point_id": final,
        "stop_reason": reason,
    }
    if mode == "cancel":
        assert doc["status"] == "canceled" and points[-1]["status"] == "canceled"
    else:
        assert run["status"] == "done"
        assert run["metrics_json"]["reported_concurrency"] == 1
    if mode == "crash":
        assert [p["status"] for p in points] == [
            "completed",
            "completed",
            "failed",
            "failed",
        ]
    if mode == "miss":
        assert run["metrics_json"]["reported_level_meets_slo"] == 0


def scan_detail(monkeypatch, tmp_path, mode, *, only=False):
    def simulate(c):
        if c == 3 and mode == "cancel":
            raise BenchmarkCancelled()
        if c == 3 and mode == "timeout":
            return ModuleResult(
                metrics={"diagnostic": {"status": "timed_out"}}, error="timeout"
            )
        raw = bfcl(c)
        if c == 3 and mode == "missing":
            raw.pop("accuracy")
        return ModuleResult(metrics=raw)

    return exercise(
        monkeypatch,
        tmp_path,
        "bfcl_v4",
        {"concurrency": 2},
        simulate,
        bfcl_concurrency_grid=[1, 3, 8],
        only=only,
    )


@pytest.mark.parametrize("mode", ["all", "timeout", "cancel", "missing"])
def test_grid_uses_submitted_case_concurrency(monkeypatch, tmp_path, mode):
    doc = scan_detail(monkeypatch, tmp_path, mode)
    (run,) = doc["runs"]
    assert run["measurement"], run["error"]
    (binding,) = doc["measurement_manifest"]["bindings"]
    assert binding["grid"] == {"axis": "case_concurrency", "levels": [1, 3, 8]}
    points = run["measurement"]["points"]
    assert [p["axes"]["case_concurrency"] for p in points] == (
        [1, 3] if mode == "cancel" else [1, 3, 8]
    )
    assert run["native_report"]["reported_point_id"] == 1
    if mode == "cancel":
        assert doc["status"] == "canceled" and points[-1]["status"] == "canceled"
        assert doc["passed"] is False
    else:
        assert run["status"] == "done" and doc["passed"]
        assert (
            points[-1]["status"] == "completed"
            and not run["metrics_json"]["c8"]["eligible"]
        )
    if mode == "timeout":
        assert points[1]["status"] == "timed_out"
    if mode == "missing":
        assert (
            points[1]["status"] == "completed"
            and not run["metrics_json"]["c3"]["valid"]
        )
        assert points[1]["readings"][0] == dict(
            id="accuracy", value=None, reason="collection_failed"
        )
    values = {
        (r["id"], r.get("stat")): r["value"]
        for r in points[0]["readings"]
        if not r.get("dimensions")
    }
    assert values["ttft", "p99"] == 100 and values["bfcl.answer_ttft", "p99"] == 400
    assert values["bfcl.passed_cases_per_hour", None] == 12.5
    assert values["bfcl.http_attempt_success_rate", None] == 0.5
    assert (
        values["total_token_rate", None] == 60
        and values["request_output_token_rate", "mean"] == 40
    )


@pytest.mark.parametrize("report", ["peak", "fixed", "slo_best"])
def test_guide_grid_keeps_each_point(monkeypatch, tmp_path, report):
    def levels(*args, **kwargs):
        raw = {f"{k}_c{c}": v for c in [1, 4] for k, v in guide(c, c == 1).items()}
        # CLI selected c1. A native peak report at c4 must not inherit c1's TPOT.
        del raw["tpot_mean_ms_c4"]
        raw.update(reported_concurrency=1, tpot_mean_ms=raw["tpot_mean_ms_c1"])
        return raw

    doc = exercise(
        monkeypatch,
        tmp_path,
        "perf_guidellm_sweep",
        dict(concurrencies="1,4", report_level=report, fixed_level=1),
        levels,
    )
    (run,) = doc["runs"]
    assert run["measurement"], run["error"]
    points = run["measurement"]["points"]
    assert [p["axes"]["concurrency"] for p in points] == [1, 4]
    assert run["native_report"]["reported_point_id"] == (2 if report == "peak" else 1)
    raw = run["metrics_json"]
    if report == "peak":
        assert "tpot_mean_ms" not in raw
    else:
        assert raw["tpot_mean_ms"] == raw["c1"]["tpot_mean_ms"]


@pytest.mark.parametrize(
    "name,raw,axis",
    [
        ("bfcl_v4", bfcl(4), "case_concurrency"),
        ("perf_guidellm", guide(4), "concurrency"),
    ],
)
def test_fixed(name, raw, axis):
    cls = get_module(name)
    catalog = build_catalog(make_bench((name, {}), (name, {"concurrency": 4})).modules)
    m = cls.measurement_provider(
        cls.ParamsSchema(concurrency=4), ModuleResult(metrics=raw)
    )
    m.validate_single(catalog, name + "#2", {axis: 4}, completed=True)
    if name == "perf_guidellm":
        values = {(r.id, r.stat): r.value for r in m.points[0].readings}
        assert values["guidellm.tpot", "mean"] == pytest.approx(181.81818)
        assert (
            values["output_token_rate", None] == 200
            and values["output_token_rate_per_slot", None] == 50
        )


def test_native_required_field_does_not_erase_graded_case(monkeypatch, tmp_path):
    import json
    import sys
    from pathlib import Path

    monkeypatch.setenv("BFCL_PYTHON", sys.executable)

    def run(command, **kwargs):
        if command[-3] == "evaluate":
            (Path(command[-1]) / "summary.json").write_text(
                json.dumps({"metrics": bfcl(1)})
            )

    monkeypatch.setattr("bench.modules.bfcl_v4.run_process", run)
    cls = get_module("bfcl_v4")
    params = cls.ParamsSchema(required_metrics=["not_collected"], concurrency=1)
    result = cls().run(
        EndpointConfig("http://localhost/v1", "mock"), params, str(tmp_path)
    )
    assert result.error and "not_collected" in result.error
    (point,) = cls.measurement_provider(params, result).points
    assert point.status == "completed" and point.readings[0].value == 0.95
    assert result.reported_point_id is None


def test_repeated_submission_and_different_grid(monkeypatch):
    bench = seal(make_bench(("bfcl_v4", {})))
    plans = []
    for levels in ([1, 2], [1, 3, 7]):
        sub, runs = submit(monkeypatch, bench, bfcl_concurrency_grid=levels)
        (mod,) = submitted_modules(sub, runs)
        assert mod.measurement_binding[2].grid.levels == levels
        plans.append(sub.execution_snapshot_json["measurement_manifest"])
    assert plans[0]["catalog"] == plans[1]["catalog"]
    assert plans[0]["bindings"] != plans[1]["bindings"]


def test_bfcl_rate_respects_previously_sealed_catalog(monkeypatch):
    from app.core.measurements import attach_measurement

    from bench.modules import scan_metrics

    cls = get_module("bfcl_v4")
    with monkeypatch.context() as old:
        old.setattr(cls, "metric_provider", staticmethod(scan_metrics.describe_bfcl))
        old.setattr(cls, "measurement_provider", staticmethod(scan_metrics.measure_bfcl))
        old.setattr(cls, "sealed_producer", None)
        bench = seal(make_bench(("bfcl_v4", {})))
        queued, queued_runs = submit(monkeypatch, bench)
    for sub, runs in [(queued, queued_runs), submit(monkeypatch, bench)]:
        (mod,) = submitted_modules(sub, runs)
        raw = ModuleResult(metrics=bfcl(1))
        attach_measurement(cls, cls.ParamsSchema(), raw, mod.measurement_binding)
        assert not any(r.id == "bfcl.passed_cases_per_hour"
                       for r in raw.measurement.points[0].readings)

    for value in (0, 12.5, None):
        raw = ModuleResult(metrics=dict(bfcl(1), passed_cases_per_hour=value))
        measured = cls.measurement_provider(cls.ParamsSchema(), raw)
        measured.validate_for(build_catalog(bench.modules), "bfcl_v4")
        (rate,) = [r for r in measured.points[0].readings if r.id == "bfcl.passed_cases_per_hour"]
        assert rate.value == value and rate.reason == ("collection_failed" if value is None else None)


def test_bfcl_partial_usage_and_task_set():
    cls = get_module("bfcl_v4")
    params = cls.ParamsSchema(task_set="bfcl-v4-multi-turn-long-context-v1")
    catalog = build_catalog(make_bench(("bfcl_v4", params.model_dump())).modules)
    raw = bfcl(1)
    raw.update(input_usage_coverage=0.5, accuracy_multi_turn_long_context=0)
    result = cls.measurement_provider(params, ModuleResult(metrics=raw))
    result.validate_for(catalog, "bfcl_v4")
    readings = result.points[0].readings
    assert [r.dimensions for r in readings if r.dimensions] == [
        {"task": "multi_turn_long_context"}
    ]
    assert {r.id for r in readings if r.reason == "insufficient_coverage"} >= {
        "total_token_rate",
        "input_token_rate",
    }


def test_auto_limit_and_warmup(monkeypatch, tmp_path):
    def probe(c, duration, phase):
        return driver._ProbeOutcome(
            c, duration, level_metrics=dict(guide(c), warmup_included=3)
        )

    doc = exercise(monkeypatch, tmp_path, "perf_guidellm_sweep", AUTO, probe)
    (run,) = doc["runs"]
    points = run["measurement"]["points"]
    assert len(points) == 3 and points[-1]["axes"]["concurrency"] == 1
    assert all(
        any(r["id"] == "guidellm.warmup_included" and r["value"] for r in p["readings"])
        for p in points
    )


def test_setup_failure_never_invents_a_fixed_point(monkeypatch, tmp_path):
    def failed(level):
        return ModuleResult(
            error="missing runtime",
            metrics={"diagnostic": {"phase": "setup", "status": "failed"}},
        )

    detail = exercise(monkeypatch, tmp_path, "bfcl_v4", {}, failed)
    (run,) = detail["runs"]
    assert run["status"] == "failed" and run["measurement"] is None
    assert run["native_report"] is None


def test_non_confirming_baseline_failure_keeps_diagnostics(monkeypatch, tmp_path):
    def probe(c, duration, phase):
        return driver._ProbeOutcome(
            c, duration, all_requests_failed=True, error="all failed"
        )

    detail = exercise(monkeypatch, tmp_path, "perf_guidellm_sweep", AUTO, probe)
    (run,) = detail["runs"]
    assert run["status"] == "failed"
    assert run["measurement"]["extension"] == {
        "final_confirmation_point_id": None,
        "stop_reason": "baseline_failed",
    }
    assert run["measurement"]["points"][0]["reason"] == "all_requests_failed"
