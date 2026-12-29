"""Exercise the producer with real Replay aggregation and frozen execution plans."""

import asyncio
import json
import threading
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from llm_metric_schema import ModuleMeasurement
from app.api import submissions
from app.core.execution import definition, definition_digest, submitted_modules
from app.core.metric_catalog import snapshot
from app.db.models import ModuleRunStatus, SubmissionStatus, UserRole
from app.queue import jobs
from bench.modules import get_module
from bench.modules.base import EndpointConfig, ModuleResult
from bench.modules.catalog import build_catalog
from bench.tests.functional.replay import ReplayTest
from test_execution_snapshot import make_bench, submit


def seal(bench):
    bench.metric_catalog_json = snapshot(bench.modules, measurement_only=bench.measurement_only is True)
    bench.sealed_digest = definition_digest(definition(bench))
    bench.is_locked = True
    return bench


def reading(measurement, name, stat=None, **dimensions):
    (found,) = [
        r
        for r in measurement.points[0].readings
        if (r.id, r.stat, r.dimensions) == (name, stat, dimensions)
    ]
    return found


def aggregate(tmp_path):
    test = ReplayTest("http://localhost", "mock", "", str(tmp_path))
    return test._aggregate(
        [
            {
                "success": True,
                "ttft_ms": 10.0,
                "prompt_tokens": 18000,
                "completion_tokens": 40,
                "total_ms": 800,
                "output_tps": 50.0,
                "cached_tokens": 0,
            },
            {
                "success": True,
                "ttft_ms": 20.0,
                "prompt_tokens": 18000,
                "completion_tokens": 60,
                "total_ms": 1000,
                "output_tps": 60.0,
                "cached_tokens": 0,
            },
        ],
        wall_time_s=2.0,
    )


def produce(params, raw):
    cls = get_module("replay")
    catalog = build_catalog(make_bench(("replay", params)).modules)
    m = cls.measurement_provider(cls.ParamsSchema(**params), ModuleResult(metrics=raw))
    m.validate_for(catalog, "replay")
    return ModuleMeasurement.model_validate_json(json.dumps(m.payload()))


def test_full_and_steady_are_not_request_speed(tmp_path):
    raw = aggregate(tmp_path)
    m = produce({"concurrency": 8}, raw)
    assert m.points[0].axes == {"concurrency": 8}
    assert reading(m, "e2e_latency", "p90").value == raw["total_time_p90_ms"]
    assert reading(m, "output_token_rate", window="full_run").value == 50
    assert reading(m, "request_output_token_rate", "mean").value == 55
    assert (
        reading(m, "replay.ttft_sample_count", input_length_bucket="16k_32k").value == 2
    )
    assert (
        reading(m, "replay.ttft_sample_count", input_length_bucket="32k_64k").value == 0
    )
    assert (
        reading(m, "ttft", "p90", input_length_bucket="32k_64k").reason == "no_samples"
    )
    assert reading(m, "cache_hit_rate").value == 0
    raw.update(steady_state_applied=0, output_tpm_full_run=600, cache_usage_coverage=0)
    m = produce({"steady_state_only": True}, raw)
    assert (
        reading(m, "cached_input_token_rate", window="full_run").reason
        == "insufficient_coverage"
    )
    assert (
        reading(m, "output_token_rate", window="steady_state").reason
        == "no_steady_window"
    )
    assert reading(m, "output_token_rate", window="full_run").value == 10
    raw.update(steady_state_applied=1)
    m = produce({"steady_state_only": True}, raw)
    assert reading(m, "output_token_rate", window="steady_state").value == 50


def test_timed_no_synthetic_axis_no_equivalent_fallback(tmp_path):
    raw = aggregate(tmp_path)
    raw.update(
        schedule_lag_p99_s=0.25,
        fell_behind=1,
        equivalent_tpm=None,
        e2e_p90_ms=67.0,
        e2e_mean_ms=53.0,
    )
    m = produce({"schedule": "timed"}, raw)
    assert m.points[0].axes == {}
    assert reading(m, "replay.fell_behind").value is True
    assert reading(m, "schedule_lag", "p99").value == 250
    assert reading(m, "e2e_latency", "p90").value == 67
    assert reading(m, "equivalent_token_rate").reason == "insufficient_coverage"
    assert not any(r.id == "output_token_rate" for r in m.points[0].readings)


def test_no_namespace_no_registration(monkeypatch):
    module = get_module("replay")
    count = module.metric_definitions[0]
    monkeypatch.setattr(module, "metric_definitions", [{**count, "id": "sample_count"}])
    with pytest.raises(ValueError, match="namespace"):
        build_catalog(make_bench(("replay", {})).modules)


def test_legacy_seal_does_not_opt_in(monkeypatch):
    bench = seal(make_bench(("replay", {})))
    del bench.metric_catalog_json["measurement_versions"]
    bench.sealed_digest = definition_digest(definition(bench))
    sub, runs = submit(monkeypatch, bench)
    assert "measurement_manifest" not in sub.execution_snapshot_json
    assert submitted_modules(sub, runs)[0].measurement_binding is None


def exercise(monkeypatch, tmp_path, *, error=None):
    bench = seal(make_bench(("replay", {"concurrency": 4})))
    bench.name = "Replay"
    sub, runs = submit(monkeypatch, bench, concurrency_override=8)
    sub.run_attempts = 1
    sub._claimed_attempt = 1
    sub.status = SubmissionStatus.RUNNING
    run = runs[0]
    run.benchmark_module_id = None
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = run
    session.query.return_value.filter_by.return_value.all.return_value = runs
    for method in (
        "_publish_run_event",
        "_publish_progress_event",
        "_release_dataset_pin",
    ):
        monkeypatch.setattr(jobs, method, lambda *a: None)
    monkeypatch.setattr("app.queue.log_capture.checkpoint_worker_log", lambda *a: None)
    raw = aggregate(tmp_path)
    monkeypatch.setattr(
        ReplayTest,
        "run",
        lambda self: SimpleNamespace(metrics={} if error else raw, error=error),
    )
    jobs._run_module_loop(
        session,
        sub,
        submitted_modules(sub, runs),
        EndpointConfig("http://test/v1", "m"),
        [],
        str(tmp_path),
        threading.Event(),
    )
    if not error:
        assert run.status == ModuleRunStatus.DONE, run.error
        assert run.metrics_json["output_tpm"] == 3000
    assert run.applied_concurrency is None
    sub.runs = runs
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
    return sub, session, response.model_dump(mode="json")


def test_worker_api_and_archive(monkeypatch, tmp_path):
    sub, session, detail = exercise(monkeypatch, tmp_path)
    run = detail["runs"][0]
    assert detail["attempt"] == 1 and detail["measurement_digest"]
    assert run["instance"] == "replay" and run["benchmark_module_id"] == 100
    assert run["measurement"]["points"][0]["axes"] == {"concurrency": 8}
    assert run["concurrency_override"]["effective"] == 8
    assert "params_enc" not in json.dumps(detail)
    from app.core.attempts import reset_attempt
    reset_attempt(sub, sub.runs)
    sub.run_attempts = 2
    assert sub.runs[0].measurement_json is None
    assert sub.prior_attempts_json[0]["runs"][0]["measurement"] == run["measurement"]
    assert not jobs._owns_attempt(session, sub)
    session.rollback.assert_called_once()


def test_error_without_observations_has_no_point(monkeypatch, tmp_path):
    _, _, detail = exercise(monkeypatch, tmp_path, error="startup failed")
    run = detail["runs"][0]
    assert run["status"] == "failed" and run["measurement"] is None


def test_old_worker_does_not_release_retry_pin():
    old = SimpleNamespace(id=11, _claimed_attempt=1)
    current = SimpleNamespace(id=11, _claimed_attempt=2)
    assert jobs.dataset_pin_owner(5, old) != jobs.dataset_pin_owner(5, current)


def test_immutable_binding(monkeypatch):
    bench = seal(
        make_bench(("replay", {"concurrency": 4}), ("replay", {"schedule": "timed"}))
    )
    sub, runs = submit(monkeypatch, bench)
    doc = deepcopy(sub.execution_snapshot_json)
    bench.metric_catalog_json["catalog"]["instances"].clear()
    assert sub.execution_snapshot_json == doc
    modules = submitted_modules(sub, runs[::-1])
    assert [m.measurement_binding[1] for m in modules] == ["replay", "replay#2"]


def test_retry_readings_never_guess_from_the_legacy_label(tmp_path):
    raw = aggregate(tmp_path)
    raw["retried_requests"] = 42
    m = produce({}, raw)
    assert reading(m, "replay.client_retried_requests").value == 0
    assert not any(r.id == "replay.origin_retried_requests" for r in m.points[0].readings)
    raw.pop("client_retried_requests")
    raw["origin_retried_requests"] = None
    m = produce({"schedule": "timed"}, raw)
    assert reading(m, "replay.client_retried_requests").reason == "collection_failed"
    assert reading(m, "replay.origin_retried_requests").reason == "insufficient_coverage"


def test_replay_judge_reader_is_part_of_the_seal(monkeypatch, tmp_path):
    cls = get_module("replay")
    sources = cls.measurement_sources
    helper = next(path for path in sources if path.name == "fixed_request_probe.py")
    bench = seal(make_bench(("replay", {})))
    sub, runs = submit(monkeypatch, bench)
    replacement = tmp_path / helper.name
    replacement.write_text("# changed reader")
    changed = tuple(replacement if p == helper else p for p in sources)
    monkeypatch.setattr(cls, "measurement_sources", changed)
    with pytest.raises(ValueError, match="measurement implementation"):
        submitted_modules(sub, runs)
    assert definition_digest(definition(bench)) != bench.sealed_digest


def test_replay_retry_coverage_never_inferred_from_legacy_alias(tmp_path):
    raw = aggregate(tmp_path)
    raw.update(retried_requests=17, client_retried_requests=0, origin_retried_requests=None)
    timed = produce({"schedule": "timed"}, raw)
    assert reading(timed, "replay.client_retried_requests").value == 0
    assert reading(timed, "replay.origin_retried_requests").reason == "insufficient_coverage"
    del raw["client_retried_requests"]
    del raw["origin_retried_requests"]
    timed = produce({"schedule": "timed"}, raw)
    assert reading(timed, "replay.client_retried_requests").reason == "collection_failed"
    assert reading(timed, "replay.origin_retried_requests").reason == "collection_failed"
    closed = produce({}, raw)
    assert not any(r.id == "replay.origin_retried_requests" for r in closed.points[0].readings)


def test_persisted_timed_readings_are_already_in_public_units(tmp_path):
    raw = aggregate(tmp_path)
    raw.update(equivalent_tpm=180, schedule_lag_p99_s=0.125, fell_behind=0)
    result = produce({"schedule": "timed"}, raw)
    assert reading(result, "equivalent_token_rate").value == 3
    assert reading(result, "schedule_lag", "p99").value == 125
    assert reading(result, "request_output_token_rate", "mean").value == 55
    assert raw["equivalent_tpm"] == 180
    assert raw["schedule_lag_p99_s"] == 0.125
