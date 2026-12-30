"""Queue/retry regressions. No broker, HTTP endpoint or GPU is needed."""
import asyncio
import errno
import hashlib
import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.api import benchmarks, submissions
from app.core.execution import SnapshotError, submitted_modules
from app.db.models import (
    Benchmark,
    BenchmarkModule,
    BenchmarkStatus,
    ModuleRunStatus,
)
from app.queue import jobs
from app.schemas.benchmarks import BenchmarkUpdate, SubmissionCreate
from fastapi import HTTPException

from bench.modules import get_module
from bench.replay_test import dataset_feed


def make_bench(*instances):
    return Benchmark(
        id=17, slug="sample", config_hash="original", version="v0", is_locked=False,
        status=BenchmarkStatus.ACTIVE, group_tags=[], modules=[
            BenchmarkModule(id=i+100, order_index=i, weight="0.5", module_name=name,
                            params_json=params, metric_configs_json=[], skip_if_prev_failed=i > 0)
            for i, (name, params) in enumerate(instances)
        ],
    )


def submit(monkeypatch, bench, **extra):
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: bench))
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    rows = []

    def add(row):
        row.id = 50 + len(rows)
        row.created_at = datetime.now(timezone.utc)
        rows.append(row)

    def send(sub_id):
        session.commit.assert_awaited_once()
        assert sub_id == rows[0].id and rows[0].execution_snapshot_json

    session.add.side_effect = add
    session.flush = AsyncMock()
    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
    monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock())
    monkeypatch.setattr(jobs, "enqueue_submission", send)
    body = SubmissionCreate(endpoint_url="http://localhost/v1", model="m", extra_params=extra)
    response = asyncio.run(submissions.submit_benchmark("sample", body, SimpleNamespace(id=1), session))
    assert response.benchmark_config_hash == "original"
    assert response.execution_digest and response.benchmark_digest
    return rows[0], rows[1:]


@pytest.mark.parametrize("extra", [
    {"expected_benchmark_config_hash": "stale"}, {"expected_benchmark_id": 99},
    {"expected_benchmark_digest": "a"*64},
])
def test_reject_drift_for_non_scan_modules(monkeypatch, extra):
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, make_bench(("replay", {})), **extra)
    assert exc.value.status_code == 409


def test_repeated_modules_worker_and_redelivery_ignore_live_definition(monkeypatch):
    bench = make_bench(("replay", {"concurrency": 2}), ("perf_guidellm_sweep", {"output_tokens": 7}),
                       ("replay", {"concurrency": 4}))
    sub, runs = submit(monkeypatch, bench, expected_benchmark_config_hash="original")
    sub.run_attempts = 0
    bench.config_hash = "new"
    bench.modules[0].params_json["concurrency"] = 8
    bench.modules[1].params_json["output_tokens"] = 9
    bench.modules.reverse()
    for run in runs:
        run.benchmark_module_id = None
        run.params_json = {}
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = sub
    session.query.return_value.filter_by.return_value.all.return_value = runs[::-1]
    monkeypatch.setattr("app.db.models.get_sync_session", lambda: session)
    monkeypatch.setattr(jobs, "clear_queue_marker", lambda _: None)
    seen = []

    def execute(_session, _sub, modules, endpoint):
        seen.append([(m.run_id, m.params_json.get("concurrency"), m.params_json.get("output_tokens"),
                      m.skip_if_prev_failed) for m in modules])
        assert modules[0].metric_configs_json
        assert modules[0].time_cap > 0
        assert modules[0].weight == "0.5"
        assert runs[0].metrics_json is None
        runs[0].metrics_json = {"prior": 42}
        runs[0].status = ModuleRunStatus.DONE
        modules[0].params_json["concurrency"] = 12

    monkeypatch.setattr(jobs, "_run_modules", execute)
    jobs._run_submission_body(sub.id)
    from app.core.attempts import worker_crashed
    worker_crashed(sub, runs, "Lost heartbeat")
    jobs._run_submission_body(sub.id, retry_attempt=1)
    assert len(seen) == 2 and seen[0] == seen[1]
    assert [row[0] for row in seen[0]] == [51, 52, 53]
    assert seen[0][0][1] == 2 and seen[0][1][2] == 7 and seen[0][2][1] == 4
    assert seen[0][2][3]
    assert any(r["metrics"] == {"prior": 42} for r in sub.prior_attempts_json[0]["runs"])
    assert sub.benchmark_config_hash == "original"


def test_missing_and_mutated_inputs_refused(monkeypatch):
    sub, runs = submit(monkeypatch, make_bench(("replay", {})), concurrency_override=3)
    assert submitted_modules(sub, runs)[0].params_json["concurrency"] == 3
    with pytest.raises(SnapshotError):
        submitted_modules(sub, [])
    sub.extra_params["concurrency_override"] = 4
    with pytest.raises(SnapshotError):
        submitted_modules(sub, runs)
    sub.execution_snapshot_json = None
    with pytest.raises(SnapshotError, match="Legacy"):
        submitted_modules(sub, runs)


def test_bfcl_grid_is_submission_local(monkeypatch):
    bench = make_bench(("bfcl_v4", {"concurrency": 3}))
    for plan in ([1, 2], [4, 8]):
        sub, runs = submit(monkeypatch, bench, bfcl_concurrency_grid=plan)
        runs[0].params_json["concurrency_grid"] = [1, 3]
        assert submitted_modules(sub, runs)[0].params_json["concurrency_grid"] == plan
    assert bench.modules[0].params_json == {"concurrency": 3}


def test_bfcl_clearing_a_submission_override_keeps_the_benchmark_grid(monkeypatch):
    params = {"concurrency": 3, "concurrency_grid": [1, 4]}
    bench = make_bench(("bfcl_v4", dict(params)))
    custom, scan = submit(monkeypatch, bench, bfcl_concurrency_grid=[2, 8])
    # Hub's bfcl_sweep: null removes the entry-level override from the request.
    default, restored = submit(monkeypatch, bench)
    assert submitted_modules(default, restored)[0].params_json["concurrency_grid"] == [1, 4]
    assert restored[0].params_json["concurrency_grid"] == [1, 4]
    assert submitted_modules(custom, scan)[0].params_json["concurrency_grid"] == [2, 8]
    before, after = custom.execution_snapshot_json, default.execution_snapshot_json
    assert before["benchmark_digest"] == after["benchmark_digest"]
    assert before["execution_digest"] != after["execution_digest"]
    assert bench.modules[0].params_json == params


def test_snapshot_has_no_plaintext_judge_key(monkeypatch):
    key = "test-judge-credential"
    sub, runs = submit(monkeypatch, make_bench(("replay", {"judge_api_key": key, "judge_api_url": "http://test/v1", "judge_model": "m"})))
    assert key not in json.dumps([sub.execution_snapshot_json, runs[0].params_json])
    assert submitted_modules(sub, runs)[0].params_json["judge_api_key"] == key


def test_rolling_profile_uses_first_build_even_on_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("REPLAY_FEED_ROOT", str(tmp_path))
    raw = b'{"example":1}\n'

    def publish(build_id):
        staged = tmp_path / f"{build_id}.jsonl"
        staged.write_bytes(raw)
        return dataset_feed.publish(tmp_path, "daily", staged, build_id=build_id, records=1,
                                    sha256=hashlib.sha256(raw).hexdigest(),
                                    built_at=datetime.now(timezone.utc))

    dataset_feed.builds_dir(tmp_path, "daily").mkdir(parents=True)
    first = publish("b1")
    sub, runs = submit(monkeypatch, make_bench(("replay", {
        "dataset_source": "auto", "dataset_profile": "daily"})))
    publish("b2")
    cls = get_module("replay")

    def resolve():
        mod = submitted_modules(sub, runs)[0]
        params = cls.ParamsSchema(**mod.params_json)
        return jobs._resolve_dataset_feed(MagicMock(), runs[0], cls, params, "replay", mod.dataset)

    for _ in range(2):
        params = resolve()
        assert params.dataset_source == "fixed"
        assert Path(params.dataset_path).samefile(first.path)
        jobs._release_dataset_pin(sub.id, runs[0])
    Path(first.path).write_bytes(raw.replace(b"1", b"2"))
    with pytest.raises(SnapshotError, match="content changed"):
        resolve()
    Path(first.path).unlink()
    with pytest.raises(SnapshotError, match="unavailable"):
        resolve()


@pytest.mark.parametrize("code", [errno.EROFS, errno.EACCES, errno.EXDEV])
def test_rolling_snapshot_pin_failure_is_actionable_and_private(tmp_path, monkeypatch, code):
    monkeypatch.setenv("REPLAY_FEED_ROOT", str(tmp_path))
    staged = tmp_path / "example.jsonl"
    raw = b"{}\n"
    staged.write_bytes(raw)
    dataset_feed.builds_dir(tmp_path, "private-profile").mkdir(parents=True)
    build = dataset_feed.publish(
        tmp_path, "private-profile", staged, build_id="private-build", records=1,
        sha256=hashlib.sha256(raw).hexdigest(), built_at=datetime.now(timezone.utc),
    )
    sub, runs = submit(monkeypatch, make_bench(("replay", {
        "dataset_source": "auto", "dataset_profile": "private-profile"})))
    before = json.dumps([sub.execution_snapshot_json, runs[0].params_json])
    mod = submitted_modules(sub, runs)[0]
    cls = get_module("replay")
    session = MagicMock()
    warning = MagicMock()
    monkeypatch.setattr(jobs.logger, "warning", warning)
    failure = OSError(code, "private-detail", str(build.path))
    monkeypatch.setattr(dataset_feed.os, "link", MagicMock(side_effect=failure))
    with pytest.raises(SnapshotError) as error:
        jobs._resolve_dataset_feed(session, runs[0], cls, cls.ParamsSchema(**mod.params_json),
                                   "replay", mod.dataset)
    message = str(error.value)
    assert errno.errorcode[code] in message and "worker" in message and "hard link" in message
    if code == errno.EROFS:
        assert "read-only" in message
    assert "private-" not in message and str(tmp_path) not in message
    assert error.value.__suppress_context__
    warning.assert_not_called()
    session.commit.assert_not_called()
    assert json.dumps([sub.execution_snapshot_json, runs[0].params_json]) == before
    assert Path(build.path).read_bytes() == raw


def test_seal_is_idempotent_and_blocks_edits_unlock_and_delete(monkeypatch):
    bench = make_bench(("replay", {}))
    session = MagicMock()
    session.execute = AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: bench))
    session.commit = AsyncMock()
    monkeypatch.setattr(benchmarks, "ensure_can_manage", lambda *a: None)
    monkeypatch.setattr(benchmarks, "_build_benchmark_response", lambda b, **kw: b.sealed_digest)
    seal = benchmarks.seal_benchmark
    digest = asyncio.run(seal(17, "original", None, session))
    assert len(digest) == 64 and asyncio.run(seal(17, "original", None, session)) == digest
    for method, args in (
        (benchmarks.update_benchmark, [BenchmarkUpdate(version="v1")]),
        (benchmarks.toggle_benchmark_lock, []), (benchmarks.delete_benchmark, []),
        (seal, ["wrong"]),
    ):
        with pytest.raises(HTTPException) as exc:
            asyncio.run(method(17, *args, None, session))
        assert exc.value.status_code == 409

def test_workspace_dataset_must_match_even_when_a_name_is_reused(tmp_path, monkeypatch):
    monkeypatch.setenv("REPLAY_FROZEN_ROOT", str(tmp_path))
    path = tmp_path / "validation.jsonl"
    path.write_bytes(b"{}\n")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setattr(dataset_feed, "resolve_frozen", lambda root, name: SimpleNamespace(
        path=str(path), sha256=digest, source_build_id="b1"))
    bench = make_bench(("replay", {"dataset_path": str(path)}))
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, bench, expected_dataset_sha256="1" * 64)
    assert exc.value.status_code == 409
    sub, runs = submit(monkeypatch, bench, expected_dataset_sha256=digest)
    mod = submitted_modules(sub, runs)[0]
    path.write_bytes(b"[]\n")
    cls = get_module("replay")
    with pytest.raises(SnapshotError, match="content changed"):
        jobs._resolve_dataset_feed(MagicMock(), runs[0], cls, cls.ParamsSchema(**mod.params_json),
                                   "replay", mod.dataset)

@pytest.mark.parametrize("module,key", [("replay", "concurrency"),
                                        ("perf_guidellm_sweep", "output_tokens")])
def test_module_loop_executes_the_submitted_input(monkeypatch, tmp_path, module, key):
    from app.db.models import SubmissionStatus

    from bench.modules.base import EndpointConfig, ModuleResult

    bench = make_bench((module, {key: 2}))
    sub, runs = submit(monkeypatch, bench)
    bench.modules[0].params_json[key] = 8
    bench.config_hash = "different"
    sub.status = SubmissionStatus.RUNNING
    modules = submitted_modules(sub, runs)
    session = MagicMock()
    session.query.return_value.filter_by.return_value.first.return_value = runs[0]
    for method in ("_publish_run_event", "_release_dataset_pin"):
        monkeypatch.setattr(jobs, method, lambda *args, **kwargs: None)
    monkeypatch.setattr("app.queue.log_capture.checkpoint_worker_log", lambda *a: None)
    seen = []

    def run(self, *, params, **kwargs):
        seen.append(getattr(params, key))
        return ModuleResult(metrics={})

    monkeypatch.setattr(get_module(module), "run", run)
    jobs._run_module_loop(session, sub, modules, EndpointConfig("http://test/v1", "m"),
                          [], str(tmp_path), threading.Event())
    assert seen == [2]
    session.get.assert_not_called()
    session.query.return_value.filter_by.assert_called_once_with(submission_id=sub.id, id=runs[0].id)
