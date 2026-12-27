"""Integration tests for concurrent worker deliveries and queue recovery.

Exercise real PostgreSQL transactions and Redis heartbeat ownership. These
tests cover data loss on restart, overlapping backend scans, active or stale
worker deliveries, and cancellation of obsolete attempts.

Skips automatically if no test Postgres/Redis is reachable — see conftest.py.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest
import pytest_asyncio
from dramatiq import Message

# app.* imports are safe here: conftest.py has already pointed settings at the
# test DB/Redis before collection imported this module.
from app.core.config import settings
from app.core.security import encrypt_api_key
from app.db.models import (
    Base,
    Submission,
    SubmissionStatus,
    User,
    _async_engine,
    _sync_engine,
    get_sync_session,
)
# Aliased so the name doesn't start with "Test" — otherwise pytest tries to
# collect it as a test case and warns.
from app.db.models import TestModule as ModuleRow
from app.queue import heartbeat as heartbeat_mod
from app.queue.heartbeat import HeartbeatMiddleware, heartbeat_key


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
def _schema():
    Base.metadata.create_all(_sync_engine)
    try:
        yield
    finally:
        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            _async_engine.dispose()
        )


@pytest.fixture()
def redis_sync():
    import redis

    client = redis.from_url(settings.REDIS_URL, decode_responses=False)
    try:
        yield client
    finally:
        client.close()


@pytest_asyncio.fixture()
async def async_pool():
    """asyncpg pools are bound to the loop that created them, and pytest-asyncio
    gives each test a fresh loop — so a connection pooled by an earlier test
    raises "attached to a different loop" here. Dispose on both sides to keep
    every pool inside a single test's loop.
    """
    await _async_engine.dispose()
    try:
        yield
    finally:
        await _async_engine.dispose()


# --------------------------------------------------------------------------- #
# 1. Heartbeat survives a Redis wipe
# --------------------------------------------------------------------------- #
def test_heartbeat_refresh_recreates_key_after_redis_wipe(monkeypatch, redis_sync):
    """The refresh loop must re-SET the key, not just EXPIRE it.

    EXPIRE on a missing key is a silent no-op, so an EXPIRE-only refresh can
    never recover from the Redis restart this test simulates.
    """
    monkeypatch.setattr(heartbeat_mod, "HEARTBEAT_INTERVAL_SECONDS", 0.1)

    submission_id = 900_000 + int(uuid.uuid4().int % 10_000)
    key = heartbeat_key(submission_id)
    redis_sync.delete(key)

    middleware = HeartbeatMiddleware()
    message = Message(
        queue_name="default",
        actor_name="run_submission",
        args=(submission_id,),
        kwargs={},
        options={},
    )

    middleware.before_process_message(None, message)
    try:
        assert redis_sync.exists(key), "heartbeat key not written on message pickup"

        # The Redis pod reschedules: unpersisted, so every key vanishes.
        redis_sync.delete(key)
        assert not redis_sync.exists(key)

        deadline = time.time() + 5.0
        while time.time() < deadline and not redis_sync.exists(key):
            time.sleep(0.05)

        assert redis_sync.exists(key), (
            "heartbeat never came back after a Redis wipe — the refresh loop is "
            "EXPIRE-only again, and the reaper will FAIL every draining submission"
        )
        # The value must be restored too, not just the TTL: it is what tells an
        # operator which pod/pid owns a submission.
        payload = json.loads(redis_sync.get(key))
        assert payload["actor"] == "run_submission"
        assert payload["pid"] > 0

        ttl = redis_sync.ttl(key)
        assert 0 < ttl <= heartbeat_mod.HEARTBEAT_TTL_SECONDS
    finally:
        middleware.after_process_message(None, message)

    assert not redis_sync.exists(key), "heartbeat key outlived the message"


def test_heartbeat_ignores_non_target_actors(redis_sync):
    """Only run_submission is heartbeated; other actors must not leak keys."""
    middleware = HeartbeatMiddleware()
    message = Message(
        queue_name="default",
        actor_name="some_other_actor",
        args=(12345,),
        kwargs={},
        options={},
    )
    middleware.before_process_message(None, message)
    assert not redis_sync.exists(heartbeat_key(12345))
    middleware.after_process_message(None, message)


# --------------------------------------------------------------------------- #
# 2. Reaper dispatches an orphaned QUEUED submission exactly once
# --------------------------------------------------------------------------- #
MODULE_NAME = "test_fake_skew"


def _ensure_module_row(session) -> None:
    if session.get(ModuleRow, MODULE_NAME) is None:
        session.add(
            ModuleRow(
                name=MODULE_NAME,
                display_name="Fake Skew (test only)",
                description="x",
                params_schema_json={},
                default_params_json={},
                metrics_schema_json={},
            )
        )
        session.commit()


def _make_orphaned_queued(session) -> int:
    """A submission that Redis lost the message for: QUEUED, old enough to be
    past the reaper's grace window, and with no queue marker."""
    from app.core.reaper import GRACE_SECONDS

    _ensure_module_row(session)

    uniq = uuid.uuid4().hex[:12]
    user = User(
        email=f"skew-{uniq}@test.local",
        username=f"skew-{uniq}",
        password_hash="x",
        role="user",
    )
    session.add(user)
    session.flush()

    # ck_submission_one_of requires exactly one of benchmark_id / module_name.
    # Recovery only ever reads the id, but the row still has to be legal.
    sub = Submission(
        user_id=user.id,
        module_name=MODULE_NAME,
        endpoint_url="http://unused.local/v1",
        endpoint_model="fake-model",
        endpoint_api_key_enc=encrypt_api_key("unused"),
        status=SubmissionStatus.QUEUED,
        created_at=datetime.utcnow() - timedelta(seconds=GRACE_SECONDS * 3),
    )
    session.add(sub)
    session.flush()
    sub_id = sub.id
    session.commit()
    return sub_id


class _BarrieredRedis:
    """Forces both reaper cycles to finish their EXISTS on `target_key` before
    either acts on the result.

    Plain asyncio.gather does NOT reliably reproduce the two-replica race — the
    coroutines can happen to run their EXISTS→send→SET straight through without
    interleaving, so the test passes against the buggy code. The barrier pins
    the interleaving that a real pair of replicas hits by chance.
    """

    def __init__(self, inner, barrier: asyncio.Barrier, target_key: str) -> None:
        self._inner = inner
        self._barrier = barrier
        self._target_key = target_key

    async def exists(self, key):
        result = await self._inner.exists(key)
        if key == self._target_key:
            # Hold here until the other reaper has also looked and seen "absent".
            await asyncio.wait_for(self._barrier.wait(), timeout=5)
        return result

    def __getattr__(self, name):
        return getattr(self._inner, name)


@pytest.mark.asyncio
async def test_orphaned_queued_is_dispatched_once_by_concurrent_reapers(monkeypatch, async_pool):
    """Two backend replicas run the reaper loop. Only one may re-enqueue.

    Without the SET NX claim both observe the marker missing and both send,
    running the submission twice concurrently against the user's endpoint.
    """
    import redis.asyncio as redis_lib

    from app.core.reaper import _recover_orphaned_queued
    from app.queue import jobs as jobs_mod

    session = get_sync_session()
    try:
        sub_id = _make_orphaned_queued(session)
    finally:
        session.close()

    sent: list[int] = []
    monkeypatch.setattr(jobs_mod.run_submission, "send", lambda i: sent.append(i))

    marker = f"{jobs_mod.QUEUE_MARKER_PREFIX}{sub_id}"
    redis_client = redis_lib.from_url(settings.REDIS_URL)
    await redis_client.delete(marker)
    try:
        barrier = asyncio.Barrier(2)
        replica_a = _BarrieredRedis(redis_client, barrier, marker)
        replica_b = _BarrieredRedis(redis_client, barrier, marker)

        await asyncio.gather(
            _recover_orphaned_queued(replica_a),
            _recover_orphaned_queued(replica_b),
        )

        assert sent.count(sub_id) == 1, (
            f"submission {sub_id} dispatched {sent.count(sub_id)}x by concurrent "
            "reapers — the SET NX claim is gone and runs will double-execute "
            "against the user's endpoint"
        )
        assert await redis_client.ttl(marker) == -1, "an accepted job can stay queued for hours"
        assert await redis_client.exists(marker), (
            "winner did not leave the marker set — the next cycle would "
            "re-dispatch this submission again"
        )
    finally:
        await redis_client.delete(marker)
        await redis_client.aclose()
        _cleanup_submission(sub_id)


@pytest.mark.asyncio
async def test_claim_is_released_when_enqueue_fails(monkeypatch, async_pool):
    """A failed send must not leave the marker behind.

    The marker is what tells the next cycle "a message is live". If a send
    failure left it set, the submission would sit QUEUED forever and the reaper
    would never look at it again.
    """
    import redis.asyncio as redis_lib

    from app.core.reaper import _recover_orphaned_queued
    from app.queue import jobs as jobs_mod

    session = get_sync_session()
    try:
        sub_id = _make_orphaned_queued(session)
    finally:
        session.close()

    def _boom(_i):
        raise RuntimeError("broker unreachable")

    monkeypatch.setattr(jobs_mod.run_submission, "send", _boom)

    marker = f"{jobs_mod.QUEUE_MARKER_PREFIX}{sub_id}"
    redis_client = redis_lib.from_url(settings.REDIS_URL)
    await redis_client.delete(marker)
    try:
        await _recover_orphaned_queued(redis_client)
        assert not await redis_client.exists(marker), (
            "claim survived a failed enqueue — this submission is now stuck "
            "QUEUED forever, invisible to every later reaper cycle"
        )
    finally:
        await redis_client.delete(marker)
        await redis_client.aclose()
        _cleanup_submission(sub_id)


def _cleanup_submission(sub_id: int) -> None:
    session = get_sync_session()
    try:
        sub = session.get(Submission, sub_id)
        if sub is not None:
            user_id = sub.user_id
            session.delete(sub)
            session.commit()
            user = session.get(User, user_id)
            if user is not None:
                session.delete(user)
                session.commit()
    finally:
        session.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [SubmissionStatus.DONE, SubmissionStatus.CANCELED, SubmissionStatus.RUNNING])
async def test_missing_heartbeat_is_not_applied_to_a_later_state(async_pool, after):
    """A completion, cancellation or redelivery commits during the Redis round trip."""
    from app.core.reaper import _reap_once

    with get_sync_session() as session:
        sub_id = _make_orphaned_queued(session)
        sub = session.get(Submission, sub_id)
        sub.status = SubmissionStatus.RUNNING
        sub.run_attempts = 1
        session.commit()

    class RacingRedis:
        async def get(self, key):
            return None

        async def exists(self, key):
            if key != heartbeat_key(sub_id):
                return True
            with get_sync_session() as worker:
                row = worker.get(Submission, sub_id)
                row.status = after
                if after == SubmissionStatus.RUNNING:
                    row.run_attempts = 2
                    row.started_at = datetime.utcnow()
                worker.commit()
            return False

        async def publish(self, *args):
            events.append(args)

    events = []
    try:
        count = await _reap_once(RacingRedis())
        with get_sync_session() as session:
            assert session.get(Submission, sub_id).status == after
        assert not events and count == 0
    finally:
        _cleanup_submission(sub_id)


@pytest.mark.asyncio
async def test_queue_recovery_skips_a_worker_that_just_claimed(monkeypatch, async_pool):
    import redis.asyncio as redis_lib

    from app.core.reaper import _recover_orphaned_queued
    from app.queue import jobs

    with get_sync_session() as session:
        sub_id = _make_orphaned_queued(session)
    marker = jobs._queue_marker_key(sub_id)
    redis_client = redis_lib.from_url(settings.REDIS_URL)
    exists = redis_client.exists

    async def worker_claimed(key):
        if key == marker:
            with get_sync_session() as worker:
                row = worker.get(Submission, sub_id)
                row.status = SubmissionStatus.RUNNING
                row.started_at = datetime.utcnow()
                worker.commit()
            await redis_client.delete(key)
        return await exists(key)

    sent = []
    monkeypatch.setattr(redis_client, "exists", worker_claimed)
    monkeypatch.setattr(jobs.run_submission, "send", sent.append)
    try:
        await _recover_orphaned_queued(redis_client)
        assert sub_id not in sent
        assert not await exists(marker)
    finally:
        await redis_client.delete(marker)
        await redis_client.aclose()
        _cleanup_submission(sub_id)


def test_previous_delivery_cannot_delete_replacement_heartbeat(redis_sync):
    """A previous worker finishes after Redis was wiped and a new owner arrived."""
    sub_id = uuid.uuid4().int % 10_000 + 900_000
    key = heartbeat_key(sub_id)
    middleware = HeartbeatMiddleware()
    message = Message(queue_name="default", actor_name="run_submission", args=(sub_id,),
                      kwargs={}, options={})
    middleware.before_process_message(None, message)
    try:
        redis_sync.set(key, b"replacement", ex=60)
        stop = Mock()
        stop.wait.side_effect = [False, True]
        middleware._refresh_loop(sub_id, stop, b"previous")
        assert redis_sync.get(key) == b"replacement"
        middleware.after_process_message(None, message)
        assert redis_sync.get(key) == b"replacement"
    finally:
        middleware.after_process_message(None, message)
        redis_sync.delete(key)


def test_live_delivery_defers_a_duplicate_but_allows_crash_recovery(redis_sync):
    from dramatiq.middleware import MiddlewareError, SkipMessage

    sub_id = uuid.uuid4().int % 10_000 + 900_000
    key = heartbeat_key(sub_id)
    first, other = HeartbeatMiddleware(), HeartbeatMiddleware()
    message = Message(queue_name="default", actor_name="run_submission", args=(sub_id,),
                      kwargs={}, options={})
    redelivery = message.copy()
    broker = Mock()
    first.before_process_message(broker, message)
    try:
        owner = redis_sync.get(key)
        with pytest.raises(SkipMessage):
            other.before_process_message(broker, redelivery)
        assert redis_sync.get(key) == owner
        broker.enqueue.assert_called_once_with(
            redelivery, delay=(heartbeat_mod.HEARTBEAT_TTL_SECONDS + 1) * 1000
        )
        broker.enqueue.side_effect = RuntimeError("broker unavailable")
        with pytest.raises(MiddlewareError, match="Could not defer"):
            other.before_process_message(broker, redelivery)
        redis_sync.delete(key)  # the old heartbeat expired before redelivery
        other.before_process_message(broker, redelivery)
        assert redis_sync.get(key) not in (None, owner)
    finally:
        first.after_process_message(broker, message)
        other.after_process_message(broker, redelivery)
    assert not redis_sync.exists(key)


def test_transient_db_failure_does_not_acknowledge_a_queued_submission(redis_sync):
    from app.queue import jobs

    sub_id = uuid.uuid4().int % 10_000 + 900_000
    marker = jobs._queue_marker_key(sub_id)
    redis_sync.set(marker, b"1")
    session = Mock()
    session.query.side_effect = RuntimeError("database restarting")
    try:
        with pytest.raises(RuntimeError, match="database restarting"):
            jobs._claim_and_execute(session, sub_id, 0, {})
        assert not redis_sync.exists(marker)
    finally:
        redis_sync.delete(marker)


def test_old_attempt_stops_generating_traffic_after_takeover():
    from app.queue.jobs import _start_cancel_watcher

    with get_sync_session() as session:
        sub_id = _make_orphaned_queued(session)
        sub = session.get(Submission, sub_id)
        sub.status = SubmissionStatus.RUNNING
        sub.run_attempts = 2
        session.commit()

    cancel, stop, watcher = _start_cancel_watcher(sub_id, attempt=1)
    try:
        assert cancel.wait(timeout=6)
    finally:
        stop.set()
        watcher.join(timeout=3)
        _cleanup_submission(sub_id)


@pytest.mark.parametrize("replacement", [False, True])
def test_dispatch_cannot_recreate_or_claim_another_producers_marker(
    redis_sync, monkeypatch, replacement,
):
    from app.queue import jobs

    sid = uuid.uuid4().int % 10_000 + 900_000
    key = jobs._queue_marker_key(sid)

    def fast_worker(submission_id):
        assert submission_id == sid and redis_sync.ttl(key) > 0
        jobs.clear_queue_marker(sid)
        if replacement:
            redis_sync.set(key, b"other", ex=60)

    monkeypatch.setattr(jobs.run_submission, "send", fast_worker)
    try:
        jobs.enqueue_submission(sid)
        if replacement:
            # A late reaper also carries the previous marker token.
            assert redis_sync.eval(jobs.DROP_CLAIM, 1, key, b"previous") == 0
            assert redis_sync.get(key) == b"other" and redis_sync.ttl(key) > 0
        else:
            assert not redis_sync.exists(key)
    finally:
        redis_sync.delete(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("exhausted", [False, True])
async def test_heartbeat_loss_only_emits_done_after_exhaustion(async_pool, redis_sync, exhausted):
    from app.core.attempts import SUBMISSION_MAX_ATTEMPTS
    from app.core.reaper import _reap_once
    from app.db.models import ModuleRunStatus, SubmissionRun

    with get_sync_session() as session:
        sid = _make_orphaned_queued(session)
        sub = session.get(Submission, sid)
        sub.status = SubmissionStatus.RUNNING
        sub.started_at = sub.created_at
        sub.run_attempts = SUBMISSION_MAX_ATTEMPTS if exhausted else 1
        run = SubmissionRun(
            submission_id=sid, module_name=MODULE_NAME, params_json={},
            status=ModuleRunStatus.RUNNING, started_at=sub.created_at,
        )
        session.add(run)
        session.commit()
        rid = run.id

    from app.queue.jobs import _queue_marker_key

    events = []
    marker = _queue_marker_key(sid)
    redis_sync.set(marker, b"left-before-claim-cleanup")

    class HeartbeatLost:
        async def get(self, key):
            return redis_sync.get(key)

        async def eval(self, *args):
            return redis_sync.eval(*args)

        async def exists(self, key):
            return key != heartbeat_key(sid)

        async def publish(self, _, payload):
            events.append(json.loads(payload)["event"])

    try:
        previous_misses = set()
        assert await _reap_once(HeartbeatLost(), previous_misses) == 0
        assert previous_misses and not events
        # A Redis restart can lose the heartbeat for one scan before refresh.
        class HeartbeatRestored(HeartbeatLost):
            async def exists(self, key):
                return True

        recovered = HeartbeatRestored()
        assert await _reap_once(recovered, previous_misses) == 0
        assert not previous_misses
        assert await _reap_once(HeartbeatLost(), previous_misses) == 0
        assert redis_sync.exists(marker)

        class ClearUnavailable(HeartbeatLost):
            async def eval(self, *args):
                raise ConnectionError("transient marker outage")

        assert await _reap_once(ClearUnavailable(), previous_misses) == 0
        with get_sync_session() as session:
            assert session.get(Submission, sid).status == SubmissionStatus.RUNNING
        assert redis_sync.exists(marker)
        assert await _reap_once(HeartbeatLost(), previous_misses) == 1
        assert not redis_sync.exists(marker)
        with get_sync_session() as session:
            sub = session.get(Submission, sid)
            run = session.get(SubmissionRun, rid)
            if exhausted:
                assert sub.status == SubmissionStatus.FAILED and sub.finished_at
                assert run.status == ModuleRunStatus.FAILED
                assert events == ["run_complete", "done"]
            else:
                assert sub.status == SubmissionStatus.QUEUED and sub.finished_at is None
                assert run.status == ModuleRunStatus.PENDING and not events
    finally:
        redis_sync.delete(marker)
        with get_sync_session() as session:
            session.query(SubmissionRun).filter_by(id=rid).delete()
            session.commit()
        _cleanup_submission(sid)
