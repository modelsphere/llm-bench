"""Integration test: a submission whose worker was killed mid-run is recovered.

Scenario this guards (the deploy-rollout case):

  1. A worker picks up a submission and starts running it (status RUNNING,
     a SubmissionRun in RUNNING with partial/garbage metrics).
  2. The worker pod is SIGKILLed (helm rollout, OOM, node DNS blip...). No
     in-process exception fires — the DB is simply left mid-flight. The reaper
     may also have flipped the submission to FAILED by the time recovery runs.
  3. Dramatiq's Redis broker redelivers the un-acked message to a new worker,
     which calls run_submission(id) again.

We don't reproduce the broker's redelivery timing (minutes, flaky) — we
reproduce the *exact DB state a kill leaves* and then invoke the actor body,
which is precisely what the new worker does. That isolates the part that is
OUR code (the reset-and-rerun reconciliation in _run_submission_body) and
asserts the recovered submission ends in the correct state, exactly once, with
no stale results carried over.

Skips automatically if no test Postgres/Redis is reachable — see conftest.py.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from pydantic import BaseModel

# app.* imports are safe here: conftest.py has already pointed settings at the
# test DB/Redis before collection imported this module.
from app.core.config import settings
from app.core.security import encrypt_api_key
from app.db.models import (
    Base,
    ModuleRunStatus,
    Submission,
    SubmissionRun,
    SubmissionStatus,
    User,
    _async_engine,
    _sync_engine,
    get_sync_session,
)
# Aliased so the names don't start with "Test" — otherwise pytest tries to
# collect these classes as test cases and warns.
from app.db.models import TestModule as ModuleRow
from bench.modules import MODULE_REGISTRY
from bench.modules.base import MetricConfig, ModuleResult, TestModule as BenchModuleBase

MODULE_NAME = "test_fake_recover"


# --------------------------------------------------------------------------- #
# A fake bench module: no LLM endpoint, deterministic metric, and a per-process
# call counter so we can prove how many times it actually executed.
# --------------------------------------------------------------------------- #
class _FakeParams(BaseModel):
    pass


class FakeRecoverModule(BenchModuleBase):
    name = MODULE_NAME
    display_name = "Fake Recover (test only)"
    description = "Test module: returns a fixed metric without calling any endpoint."
    ParamsSchema = _FakeParams
    default_metric_configs = [
        MetricConfig(key="quality", role="score", formula="passthrough", weight=1.0)
    ]

    run_count = 0  # incremented once per successful run() in this process

    def run(self, endpoint, params, output_dir, progress_cb=None, cancel_event=None):
        type(self).run_count += 1
        if progress_cb is not None:
            progress_cb(0.5, "halfway")
        # A value distinct from the "stale" sentinel we seed the killed run with,
        # so we can tell a fresh result apart from a carried-over one.
        return ModuleResult(metrics={"quality": 0.85})


def _services_available() -> bool:
    try:
        import psycopg2
        import redis

        psycopg2.connect(settings.DATABASE_URL_SYNC).close()
        redis.from_url(settings.REDIS_URL).ping()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _services_available(),
    reason="needs a test Postgres + Redis (see tests/conftest.py for docker one-liners)",
)


@pytest.fixture(scope="module", autouse=True)
def _schema_and_registry():
    """Create the schema once and register the fake module for the test session."""
    Base.metadata.create_all(_sync_engine)
    MODULE_REGISTRY[MODULE_NAME] = FakeRecoverModule
    try:
        yield
    finally:
        MODULE_REGISTRY.pop(MODULE_NAME, None)
        # Drop async engine connections so the process exits cleanly.
        import asyncio

        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            _async_engine.dispose()
        )


@pytest.fixture()
def session():
    s = get_sync_session()
    try:
        yield s
    finally:
        s.close()


def _ensure_module_row(session):
    if session.get(ModuleRow, MODULE_NAME) is None:
        session.add(
            ModuleRow(
                name=MODULE_NAME,
                display_name="Fake Recover (test only)",
                description="x",
                params_schema_json={},
                default_params_json={},
                metrics_schema_json={},
            )
        )
        session.commit()


def _make_killed_submission(session, leftover_status: SubmissionStatus):
    """Seed exactly what a SIGKILLed worker leaves behind: a submission in
    `leftover_status` with a half-written, stale SubmissionRun."""
    _ensure_module_row(session)

    # The test DB persists across runs (it's a throwaway service, not dropped
    # between invocations); a random suffix keeps email/username unique.
    uniq = uuid.uuid4().hex[:12]
    user = User(
        email=f"rerun-{uniq}@test.local",
        username=f"rerun-{uniq}",
        password_hash="x",
        role="user",
    )
    session.add(user)
    session.flush()

    sub = Submission(
        user_id=user.id,
        module_name=MODULE_NAME,
        endpoint_url="http://unused.local/v1",
        endpoint_model="fake-model",
        endpoint_api_key_enc=encrypt_api_key("unused"),
        status=leftover_status,
        # Older than the reaper's grace window: this is a genuinely stuck run.
        started_at=datetime.utcnow() - timedelta(seconds=300),
        error="Worker crashed: SIGKILL (will retry)",
    )
    session.add(sub)
    session.flush()

    run = SubmissionRun(
        submission_id=sub.id,
        module_name=MODULE_NAME,
        params_json={},
        status=ModuleRunStatus.RUNNING,
        started_at=datetime.utcnow() - timedelta(seconds=300),
        # Stale partial data from the attempt that was killed. If recovery
        # "resumed" instead of restarting, this sentinel would survive.
        metrics_json={"quality": 0.0, "stale": True},
        score=0.0,
        passed=False,
        error="partway through when killed",
    )
    session.add(run)
    session.commit()
    return sub.id, run.id


@pytest.mark.parametrize(
    "leftover_status",
    [SubmissionStatus.RUNNING, SubmissionStatus.FAILED],
    ids=["killed-left-RUNNING", "reaper-marked-FAILED"],
)
def test_killed_submission_reruns_to_completion(session, leftover_status):
    from app.queue.jobs import run_submission

    sub_id, run_id = _make_killed_submission(session, leftover_status)
    FakeRecoverModule.run_count = 0

    # This is exactly what the redelivered message does on a fresh worker.
    run_submission(sub_id)

    # Re-read from a clean session so we see committed state, not identity-map.
    session.expire_all()
    sub = session.get(Submission, sub_id)
    runs = session.query(SubmissionRun).filter_by(submission_id=sub_id).all()

    # --- ran exactly once during recovery ---------------------------------- #
    assert FakeRecoverModule.run_count == 1

    # --- submission state is correct & coherent ---------------------------- #
    assert sub.status == SubmissionStatus.DONE
    assert sub.error is None
    assert sub.score_total is not None
    assert sub.passed is not None
    assert sub.started_at is not None and sub.finished_at is not None
    assert sub.finished_at >= sub.started_at
    # --- run rows: no duplicates, fresh result, stale data discarded ------- #
    assert len(runs) == 1, "recovery must reuse the run row, not create a duplicate"
    r = runs[0]
    assert r.id == run_id
    assert r.status == ModuleRunStatus.DONE
    assert r.metrics_json == {"quality": 0.85}
    assert "stale" not in (r.metrics_json or {})
    assert r.error is None
    assert r.started_at is not None and r.finished_at is not None


def test_done_submission_is_not_rerun(session):
    """A submission already DONE must be left untouched (no accidental rerun)."""
    from app.queue.jobs import run_submission

    sub_id, _ = _make_killed_submission(session, SubmissionStatus.RUNNING)
    # First recovery completes it.
    run_submission(sub_id)
    session.expire_all()
    assert session.get(Submission, sub_id).status == SubmissionStatus.DONE

    # A spurious second delivery must be a no-op.
    FakeRecoverModule.run_count = 0
    run_submission(sub_id)
    assert FakeRecoverModule.run_count == 0
    session.expire_all()
    assert session.get(Submission, sub_id).status == SubmissionStatus.DONE


@pytest.mark.parametrize("accuracy, passed", [(0.5, False), (0.9, True)])
def test_bfcl_retry_keeps_frozen_rules_through_final_scoring(session, monkeypatch, accuracy, passed):
    from app.queue.jobs import run_submission
    from bench.modules.bfcl_v4 import BFCLV4Module

    frozen = [
        {"key": "accuracy", "role": "redline", "min_val": 0.8},
        {"key": "total_tpm", "role": "score", "formula": "passthrough"},
        {"key": "admin_display", "role": "display"},
    ]

    class FakeBFCL(BFCLV4Module):
        def run(self, endpoint, params, output_dir, progress_cb=None, cancel_event=None):
            assert endpoint.run_context["metric_configs"] == frozen
            return ModuleResult(
                metrics={"accuracy": accuracy, "total_tpm": 1234, "current_attempt": 1},
                extra_display_configs=[{"key": "current_attempt", "role": "display"}],
            )

    monkeypatch.setitem(MODULE_REGISTRY, "bfcl_v4", FakeBFCL)
    if session.get(ModuleRow, "bfcl_v4") is None:
        session.add(ModuleRow(
            name="bfcl_v4", display_name="BFCL", description="x",
            params_schema_json={}, default_params_json={}, metrics_schema_json={},
        ))
    sub_id, run_id = _make_killed_submission(session, SubmissionStatus.FAILED)
    sub = session.get(Submission, sub_id)
    sub.module_name = "bfcl_v4"
    run = session.get(SubmissionRun, run_id)
    run.module_name = "bfcl_v4"
    run.frozen_metric_configs_json = frozen
    run.metric_configs_json = [*frozen, {"key": "prior_attempt", "role": "display"}]
    session.commit()

    run_submission(sub_id)

    session.expire_all()
    sub = session.get(Submission, sub_id)
    run = session.get(SubmissionRun, run_id)
    assert sub.status == SubmissionStatus.DONE
    assert run.status == ModuleRunStatus.DONE
    assert run.passed is sub.passed is passed
    assert run.score == sub.score_total == 1234
    assert run.frozen_metric_configs_json == frozen
    assert run.metric_configs_json[:len(frozen)] == frozen
    keys = {c["key"] for c in run.metric_configs_json}
    assert "current_attempt" in keys and "prior_attempt" not in keys


def _make_finishing_bfcl_scan(session):
    if session.get(ModuleRow, "bfcl_v4") is None:
        session.add(ModuleRow(
            name="bfcl_v4", display_name="BFCL", description="x",
            params_schema_json={}, default_params_json={}, metrics_schema_json={},
        ))
    sub_id, run_id = _make_killed_submission(session, SubmissionStatus.RUNNING)
    sub = session.get(Submission, sub_id)
    sub.module_name = "bfcl_v4"
    sub.passed, sub.score_total = True, 1234
    run = session.get(SubmissionRun, run_id)
    run.module_name = "bfcl_v4"
    run.params_json = {"concurrency_grid": [1, 2]}
    run.status = ModuleRunStatus.DONE
    run.passed, run.score = True, 1234
    run.error = None
    run.metrics_json = {"accuracy": 0.9, "total_tpm": 1234, "sweep_canceled": 0, "sweep_complete": 1}
    session.commit()
    return sub_id, run_id, sub.user_id


def _cancel_from_fresh_session(sub_id, user_id, application_name):
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

    from app.api.submissions import cancel_submission

    async def cancel():
        engine = create_async_engine(settings.DATABASE_URL, connect_args={
            "server_settings": {"application_name": application_name},
        })
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                return await cancel_submission(sub_id, SimpleNamespace(id=user_id, role="user"), session)
        finally:
            await engine.dispose()

    return asyncio.run(cancel())


def test_cancel_endpoint_invalidates_a_scan_that_already_committed_its_run(session):
    sub_id, run_id, user_id = _make_finishing_bfcl_scan(session)
    # Release the caller's read transaction before the independent API request.
    session.commit()
    response = _cancel_from_fresh_session(sub_id, user_id, "bfcl-cancel-after-run")
    assert response.status == "canceled" and response.passed is False
    session.expire_all()
    sub = session.get(Submission, sub_id)
    run = session.get(SubmissionRun, run_id)
    assert sub.status == SubmissionStatus.CANCELED and sub.passed is False
    assert run.status == ModuleRunStatus.FAILED and run.passed is False
    assert run.score == sub.score_total == 0
    assert run.metrics_json["sweep_canceled"] == 1
    assert run.metrics_json["sweep_complete"] == 0
    assert run.metrics_json["accuracy"] == 0.9


def test_cancel_request_waiting_on_finalization_cannot_overwrite_done(session):
    import time
    from concurrent.futures import ThreadPoolExecutor
    from contextlib import closing

    import psycopg2
    from fastapi import HTTPException

    sub_id, run_id, user_id = _make_finishing_bfcl_scan(session)
    sub = session.get(Submission, sub_id)
    session.refresh(sub, with_for_update=True)
    tag = f"bfcl-cancel-race-{sub_id}"
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(_cancel_from_fresh_session, sub_id, user_id, tag)
        try:
            # Wait for PostgreSQL to confirm the API request is blocked by the
            # worker's finalization lock. No scheduling sleeps or timing guesses.
            with closing(psycopg2.connect(settings.DATABASE_URL_SYNC)) as observer:
                observer.autocommit = True
                with observer.cursor() as cursor:
                    deadline = time.monotonic() + 10
                    while time.monotonic() < deadline:
                        cursor.execute(
                            "SELECT 1 FROM pg_stat_activity WHERE application_name=%s "
                            "AND wait_event_type='Lock'", (tag,),
                        )
                        if cursor.fetchone():
                            break
                        if future.done():
                            future.result()
                            pytest.fail("cancel request bypassed the finalization lock")
                    else:
                        pytest.fail("cancel request did not reach the finalization lock")
            sub.status = SubmissionStatus.DONE
            session.commit()
            with pytest.raises(HTTPException) as exc:
                future.result(timeout=10)
            assert exc.value.status_code == 409
        finally:
            session.rollback()
    session.expire_all()
    assert session.get(Submission, sub_id).status == SubmissionStatus.DONE
    run = session.get(SubmissionRun, run_id)
    assert run.status == ModuleRunStatus.DONE and run.passed is True
    assert run.metrics_json["sweep_canceled"] == 0


def test_resurrection_is_bounded_by_run_attempts(session):
    """A killed worker's message is redelivered forever otherwise.

    Dramatiq's own `retries` never bounds this: a broker redelivery after a hard
    worker death arrives as a FRESH delivery with retries=0, so
    SUBMISSION_MAX_RETRIES is never consumed. Meanwhile the reaper has already
    marked the submission FAILED. The two recovery paths don't know about each
    other, so the submission resurrects and re-runs every module from scratch —
    observed in the wild twice, ~9h per cycle. submissions.run_attempts is the
    row-local counter that stops it.
    """
    from app.queue.jobs import SUBMISSION_MAX_ATTEMPTS, run_submission

    sub_id, _ = _make_killed_submission(session, SubmissionStatus.FAILED)

    # Pretend the allowance is already spent, as it would be after repeated kills.
    sub = session.get(Submission, sub_id)
    sub.run_attempts = SUBMISSION_MAX_ATTEMPTS
    sub.status = SubmissionStatus.FAILED
    session.commit()

    FakeRecoverModule.run_count = 0
    run_submission(sub_id)

    session.expire_all()
    sub = session.get(Submission, sub_id)
    assert FakeRecoverModule.run_count == 0, "the exhausted submission must not run again"
    assert sub.run_attempts == SUBMISSION_MAX_ATTEMPTS
    assert sub.status == SubmissionStatus.FAILED
    assert "attempts" in (sub.error or "").lower(), (
        "the give-up reason must say why, not look like a generic crash"
    )


def test_attempts_are_counted_before_the_run_so_a_hard_death_still_burns_one(session):
    """The counter must increment up-front — a worker that dies mid-run never
    gets to record anything afterwards, which is precisely the case it bounds."""
    from app.queue.jobs import run_submission

    sub_id, _ = _make_killed_submission(session, SubmissionStatus.RUNNING)
    FakeRecoverModule.run_count = 0

    run_submission(sub_id)

    session.expire_all()
    assert session.get(Submission, sub_id).run_attempts == 1


def test_terminal_submission_does_not_consume_an_attempt(session):
    """A spurious redelivery of a DONE run must be a no-op, not an attempt burn —
    otherwise repeated redeliveries could exhaust a healthy submission."""
    from app.queue.jobs import run_submission

    sub_id, _ = _make_killed_submission(session, SubmissionStatus.RUNNING)
    run_submission(sub_id)
    session.expire_all()
    assert session.get(Submission, sub_id).status == SubmissionStatus.DONE
    attempts_after_success = session.get(Submission, sub_id).run_attempts

    run_submission(sub_id)  # spurious redelivery
    session.expire_all()
    assert session.get(Submission, sub_id).run_attempts == attempts_after_success


def _fresh_submission(session):
    sid, rid = _make_killed_submission(session, SubmissionStatus.QUEUED)
    sub = session.get(Submission, sid)
    run = session.get(SubmissionRun, rid)
    sub.error = sub.started_at = None
    run.status = ModuleRunStatus.PENDING
    run.started_at = run.error = run.metrics_json = run.score = run.passed = None
    session.commit()
    return sid, rid, sub.user_id


def test_worker_crash_requeues_cleanly_without_exposing_terminal_failure(session, monkeypatch):
    import gzip

    from app.queue import jobs
    from app.queue.log_capture import BoundedLogBuffer, _persist

    sid, rid, _ = _fresh_submission(session)
    sub = session.get(Submission, sid)
    sub.execution_snapshot_json = {"measurement_manifest": {"measurement_only": True}}
    session.commit()

    def interrupt(worker, *args):
        run = worker.get(SubmissionRun, rid)
        run.status = ModuleRunStatus.RUNNING
        run.measurement_json = {"points": [{"stale": True}]}
        worker.commit()
        raise RuntimeError("controlled worker crash")

    with monkeypatch.context() as fault:
        fault.setattr(jobs, "_run_modules", interrupt)
        with pytest.raises(RuntimeError, match="controlled worker crash"):
            jobs.run_submission(sid)

    session.expire_all()
    run = session.get(SubmissionRun, rid)
    assert sub.status == SubmissionStatus.QUEUED
    assert sub.started_at is sub.finished_at is sub.error is None
    assert run.status == ModuleRunStatus.PENDING and run.measurement_json is None
    (prior,) = sub.prior_attempts_json
    assert prior["attempt"] == 1 and prior["status"] == "failed"
    assert prior["runs"][0]["measurement"] == {"points": [{"stale": True}]}
    assert prior["runs"][0]["passed"] is None

    jobs.run_submission(sid)  # Broker redelivery without a retry header.
    session.expire_all()
    assert sub.status == SubmissionStatus.DONE and sub.run_attempts == 2
    assert len(sub.prior_attempts_json) == 1
    assert run.measurement_json is None and run.passed is None
    before = sub.worker_log_gz
    assert b"attempt 2/" in gzip.decompress(before)
    old = BoundedLogBuffer(attempt=1)
    old.append("delayed log from the old worker")
    _persist(sid, old)
    jobs.run_submission(sid)
    session.expire_all()
    assert sub.worker_log_gz == before


def test_failed_measurement_cannot_be_revived_by_delivery(session, monkeypatch):
    from app.queue import jobs

    sid, rid, _ = _fresh_submission(session)
    sub = session.get(Submission, sid)
    sub.execution_snapshot_json = {"measurement_manifest": {"measurement_only": True}}
    session.commit()
    with monkeypatch.context() as fault:
        fault.setattr(FakeRecoverModule, "run", lambda *a, **kw: ModuleResult(error="failed"))
        jobs.run_submission(sid)
    session.expire_all()
    assert sub.status == SubmissionStatus.FAILED
    finished_at = sub.finished_at
    jobs.run_submission(sid)
    session.expire_all()
    assert sub.status == SubmissionStatus.FAILED and sub.finished_at == finished_at
    assert sub.run_attempts == 1
    run = session.get(SubmissionRun, rid)
    assert run.status == ModuleRunStatus.FAILED and run.error == "failed"


@pytest.mark.parametrize("only", [True, False])
def test_cancel_while_non_cooperative_module_returns_success(session, monkeypatch, only):
    from app.queue import jobs

    sid, rid, uid = _fresh_submission(session)
    sub = session.get(Submission, sid)
    if only:
        sub.execution_snapshot_json = {"measurement_manifest": {"measurement_only": True}}
        session.commit()

    def late_success(*args, **kwargs):
        _cancel_from_fresh_session(sid, uid, "cancel-before-return")
        with get_sync_session() as observer:
            assert observer.get(SubmissionRun, rid).status == ModuleRunStatus.FAILED
        return ModuleResult(metrics={"quality": 1.0})

    monkeypatch.setattr(FakeRecoverModule, "run", late_success)
    jobs.run_submission(sid)
    session.expire_all()
    run = session.get(SubmissionRun, rid)
    assert sub.status == SubmissionStatus.CANCELED
    assert run.status == ModuleRunStatus.FAILED and run.error == "Canceled"
    assert run.passed is sub.passed is (None if only else False)
    assert run.metrics_json == {"quality": 1.0}


@pytest.mark.asyncio
async def test_receipt_survives_broker_outage_and_cancellation_closes_pending_runs(
    session, monkeypatch,
):
    import asyncio

    import httpx
    from fastapi import FastAPI
    from sqlalchemy import text

    from app.api import submissions
    from app.core.auth import create_access_token
    from app.db.models import _async_session_factory
    from app.queue import jobs

    seed, _, uid = _fresh_submission(session)
    await asyncio.to_thread(_cancel_from_fresh_session, seed, uid, "seed")
    assert session.scalar(text("show timezone")) == "UTC"
    app = FastAPI()
    app.include_router(submissions.router)
    token = create_access_token({"sub": str(uid), "role": "user"})

    def outage(_):
        raise ConnectionError("broker restarting")

    monkeypatch.setattr(jobs.run_submission, "send", outage)
    await _async_engine.dispose()
    try:
        async with _async_session_factory() as api:
            assert await api.scalar(text("show timezone")) == "UTC"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            header = {"Authorization": f"Bearer {token}"}
            receipt = await client.post(
                f"/submissions/modules/{MODULE_NAME}/submit", headers=header,
                json={"endpoint_url": "http://unused.local/v1", "model": "test"},
            )
            assert receipt.status_code == 202, receipt.text
            sid = receipt.json()["id"]
            marker = jobs._queue_marker_key(sid)
            assert jobs._get_redis().ttl(marker) > 0
            path = f"/submissions/{sid}"
            canceled = await client.post(f"{path}/cancel", headers=header)
            assert canceled.status_code == 200
            sub = session.get(Submission, sid)
            assert sub.created_at <= sub.finished_at
            run = session.query(SubmissionRun).filter_by(submission_id=sid).one()
            assert run.status == ModuleRunStatus.SKIPPED
            assert run.finished_at == sub.finished_at and run.passed is None
            jobs._get_redis().delete(marker)
    finally:
        await _async_engine.dispose()


@pytest.mark.asyncio
async def test_log_stream_authorizes_query_or_header_and_rejects_strangers(session):
    import asyncio

    import httpx
    from fastapi import FastAPI

    from app.api import submissions
    from app.core.auth import create_access_token

    sid, _, uid = _fresh_submission(session)
    other, _, stranger = _fresh_submission(session)
    await asyncio.to_thread(_cancel_from_fresh_session, sid, uid, "stream-owner")
    await asyncio.to_thread(_cancel_from_fresh_session, other, stranger, "stream-other")
    app = FastAPI()
    app.include_router(submissions.router)
    data = {"sub": str(uid), "role": "user"}
    token = create_access_token(data)
    expired = create_access_token(data, expires_delta=timedelta(minutes=-5))
    outsider = create_access_token({"sub": str(stranger), "role": "user"})
    path = f"/submissions/{sid}/logs"
    header = {"Authorization": f"Bearer {token}"}
    await _async_engine.dispose()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get(path)).status_code == 401
            assert (await client.get(path, params={"token": expired})).status_code == 401
            assert (await client.get(path, params={"token": outsider})).status_code == 403
            for kwargs in [
                {"params": {"token": token}},
                {"headers": header},
                {"params": {"token": expired}, "headers": header},
            ]:
                stream = await client.get(path, **kwargs)
                assert stream.status_code == 200 and '"status": "canceled"' in stream.text
    finally:
        await _async_engine.dispose()


def test_cancellation_during_setup_does_not_start_inference(session, monkeypatch):
    from app.queue import jobs

    sid, rid, uid = _fresh_submission(session)
    resolve = jobs._resolve_dataset_feed

    def cancel_in_setup(*args, **kwargs):
        _cancel_from_fresh_session(sid, uid, "cancel-during-setup")
        return resolve(*args, **kwargs)

    monkeypatch.setattr(jobs, "_resolve_dataset_feed", cancel_in_setup)
    FakeRecoverModule.run_count = 0
    jobs.run_submission(sid)
    session.expire_all()
    assert not FakeRecoverModule.run_count
    assert session.get(Submission, sid).status == SubmissionStatus.CANCELED
    assert session.get(SubmissionRun, rid).status == ModuleRunStatus.FAILED
