"""Managed executions keep observations without producing a native verdict."""

import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

from app.api.benchmarks import _compute_config_hash, _validate_module_weights
from app.core.execution import SnapshotError, definition, submitted_modules
from app.core.metric_catalog import snapshot
from app.queue import jobs
from app.schemas.benchmarks import BenchmarkModuleCreate
from bench.modules import evaluator, get_module
from bench.modules.base import EndpointConfig, ModuleResult
from test_execution_snapshot import make_bench, submit
from test_replay_measurement import seal
from test_scan_measurements import (
    auto_detail,
    bfcl,
    driver,
    exercise,
    guide,
    scan_detail,
)


def _no_verdict(*args, **kwargs):
    pytest.fail("A measurement-only run invoked native scoring or report selection")


def managed_detail(monkeypatch, tmp_path, mode):
    monkeypatch.setattr(jobs, "evaluate", _no_verdict)
    monkeypatch.setattr(evaluator, "evaluate", _no_verdict)
    monkeypatch.setattr(driver, "_select_reported_level", _no_verdict)
    monkeypatch.setattr(driver, "_promote_canonical", _no_verdict)
    if mode.startswith("auto-"):
        return auto_detail(monkeypatch, tmp_path, mode[5:], only=True)
    if mode == "grid":

        def levels(*args, **kwargs):
            raw = {f"{k}_c{c}": v for c in [1, 4] for k, v in guide(c, c == 1).items()}
            # RealWorldTest also promotes a CLI summary before the platform sees it.
            raw.update(reported_concurrency=1, ttft_p99_ms=100, output_tps_mean=50,
                       uptime=1.0, http_status_200=40)
            return raw

        return exercise(
            monkeypatch,
            tmp_path,
            "perf_guidellm_sweep",
            dict(concurrencies="1,4"),
            levels,
            only=True,
        )
    return scan_detail(monkeypatch, tmp_path, mode, only=True)


@pytest.mark.parametrize(
    "mode",
    [
        "all",
        "timeout",
        "missing",
        "cancel",
        "grid",
        "auto-crash",
        "auto-retry",
        "auto-miss",
        "auto-cancel",
    ],
)
def test_no_native_judgment(monkeypatch, tmp_path, mode):
    doc = managed_detail(monkeypatch, tmp_path, mode)
    (run,) = doc["runs"]
    assert (
        doc["measurement_only"]
        is doc["measurement_manifest"]["measurement_only"]
        is True
    )
    assert doc["score_total"] is doc["passed"] is run["passed"] is run["score"] is None
    assert not run["metric_configs_json"] and run.get("native_report") is None
    raw = run["metrics_json"] or {}
    assert "reported_concurrency" not in raw and "accuracy" not in raw
    assert all("eligible" not in v for v in raw.values() if isinstance(v, dict))
    assert doc["status"] == ("canceled" if mode.endswith("cancel") else "done"), run[
        "error"
    ]
    points = run["measurement"]["points"]
    if mode.startswith("auto-"):
        assert run["measurement"]["extension"]["final_confirmation_point_id"] == {
            "auto-retry": 4,
            "auto-miss": 3,
        }.get(mode)
    elif mode == "grid":
        assert [p["axes"]["concurrency"] for p in points] == [1, 4]
        assert set(raw) == {"c1", "c4", "http_status_200"}
        assert raw["http_status_200"] == 40 and raw["c1"]["ttft_p99_ms"] == 100
    else:
        assert [p["axes"]["case_concurrency"] for p in points] == (
            [1, 3] if mode == "cancel" else [1, 3, 8]
        )
        assert points[0]["readings"][0]["value"] == 0.95
        if mode == "timeout":
            assert (
                points[1]["status"] == "timed_out"
                and points[2]["status"] == "completed"
            )
        if mode == "missing":
            assert points[1]["readings"][0]["value"] is None


def test_graded_cases_survive_missing_signals(monkeypatch, tmp_path):
    monkeypatch.setenv("BFCL_PYTHON", sys.executable)

    def run(command, **kwargs):
        if command[-3] == "evaluate":
            data = bfcl(1)
            data.update(ttft_coverage=0.3)
            (Path(command[-1]) / "summary.json").write_text(
                json.dumps({"metrics": data})
            )

    monkeypatch.setattr("bench.modules.bfcl_v4.run_process", run)
    cls = get_module("bfcl_v4")
    params = cls.ParamsSchema(
        required_metrics=["not_collected"], concurrency=1, min_ttft_coverage=0.8
    )
    result = cls().run(
        EndpointConfig(
            "http://localhost/v1", "mock", run_context={"measurement_only": True}
        ),
        params,
        str(tmp_path),
    )
    assert not result.error
    assert result.observations[0].details["collection_issues"] == [
        "BFCL required metric unavailable: not_collected",
        "BFCL telemetry coverage below threshold: ttft_coverage",
    ]
    assert cls.measurement_provider(params, result).points[0].readings[0].value == 0.95


def test_grid_without_tpm_and_without_any_success(monkeypatch, tmp_path):
    def simulate(c):
        return ModuleResult(metrics={"accuracy": 0.0})

    def failed(c):
        return ModuleResult(
            error="no data", metrics={"diagnostic": {"status": "failed"}}
        )

    for stub, status in ((simulate, "done"), (failed, "failed")):
        doc = exercise(
            monkeypatch,
            tmp_path,
            "bfcl_v4",
            {},
            stub,
            only=True,
            bfcl_concurrency_grid=[1, 2],
        )
        (run,) = doc["runs"]
        assert doc["status"] == run["status"] == status
        assert run["score"] is run["passed"] is doc["passed"] is None
        assert len(run["measurement"]["points"]) == 2


def test_frozen_mode_and_identity(monkeypatch):
    bench = make_bench(("bfcl_v4", {}))
    bench.modules[0].weight = 0
    native_hash = _compute_config_hash(bench)
    native_preview = snapshot(bench.modules)["preview_digest"]
    bench.measurement_only = True
    assert _compute_config_hash(bench) != native_hash
    with pytest.raises(HTTPException, match="Seal"):
        submit(monkeypatch, bench)
    seal(bench)
    assert native_preview != bench.metric_catalog_json["preview_digest"]
    sub, runs = submit(monkeypatch, bench)
    bench.measurement_only = False
    bench.modules[0].metric_configs_json = [dict(key="accuracy", role="redline")]
    for _ in range(2):
        (module,) = submitted_modules(sub, runs)
        assert not module.metric_configs_json and module.measurement_binding
        assert module.implementation.startswith("measurement_only:")
    sub.execution_snapshot_json["measurement_manifest"].pop("measurement_only")
    with pytest.raises(SnapshotError):
        submitted_modules(sub, runs)


@pytest.mark.parametrize(
    "invalid",
    [
        dict(weight=1),
        dict(skip_if_prev_failed=True),
        dict(metric_configs=[dict(key="accuracy", role="redline")]),
        dict(metric_configs=[dict(key="total_tpm", role="score")]),
    ],
)
def test_conflicting_rules_rejected_at_both_boundaries(invalid):
    mod = BenchmarkModuleCreate(
        module_name="bfcl_v4", params_json={}, order_index=0, **{"weight": 0, **invalid}
    )
    with pytest.raises(HTTPException, match="Measurement-only"):
        _validate_module_weights([mod], measurement_only=True)
    bench = make_bench(("bfcl_v4", {}))
    bench.measurement_only = True
    row = bench.modules[0]
    row.metric_configs_json = mod.metric_configs
    row.weight = mod.weight
    row.skip_if_prev_failed = mod.skip_if_prev_failed
    with pytest.raises(SnapshotError, match="Measurement-only"):
        definition(bench)


@pytest.mark.parametrize("only", [True, False])
def test_heartbeat_loss_is_an_execution_error(monkeypatch, only):
    import asyncio
    from datetime import datetime, timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from app.core import reaper
    from app.core.attempts import SUBMISSION_MAX_ATTEMPTS
    from app.db.models import ModuleRunStatus

    sub = SimpleNamespace(
        id=1,
        run_attempts=SUBMISSION_MAX_ATTEMPTS,
        status="running",
        started_at=datetime.utcnow() - timedelta(hours=1),
        execution_snapshot_json={"measurement_manifest": {"measurement_only": True}}
        if only
        else {},
    )
    run = SimpleNamespace(id=2, module_name="agentic", status=ModuleRunStatus.RUNNING)
    factory = MagicMock()
    session = factory.return_value.__aenter__.return_value
    session.refresh = AsyncMock()
    session.execute.return_value = SimpleNamespace(scalars=lambda: [sub])
    session.scalars.return_value = [run]
    monkeypatch.setattr(reaper, "_async_session_factory", factory)
    redis = AsyncMock()
    redis.exists.return_value = False
    assert asyncio.run(reaper._reap_once(redis)) == 1
    assert sub.status.value == run.status.value == "failed"
    assert run.passed is (None if only else False)
    assert json.loads(redis.publish.await_args_list[0].args[1])["passed"] is run.passed
