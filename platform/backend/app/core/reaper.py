"""Reconcile durable submissions with transient Redis worker and queue state.

Workers heartbeat throughout an attempt. On heartbeat loss a locked check
protects later owners, cancellation and already completed submissions.
A retryable crash returns to QUEUED so the queue sweep also recovers a lost
broker redelivery. Only exhaustion produces terminal failure events.
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.core.attempts import worker_crashed
from app.core.config import settings
from app.db.models import (
    Submission,
    SubmissionRun,
    SubmissionStatus,
    _async_session_factory,
)
from app.queue.heartbeat import HEARTBEAT_KEY_PREFIX

logger = logging.getLogger(__name__)

REAP_INTERVAL_SECONDS = 30
GRACE_SECONDS = 90  # > HEARTBEAT_TTL_SECONDS (60); avoid false positives on slow start


def _to_naive_utc(dt: datetime | None) -> datetime | None:
    """Normalize a datetime to naive-UTC. Postgres TIMESTAMPTZ columns come
    back as tz-aware while we set fields with datetime.utcnow() (naive);
    mixing the two raises TypeError on comparison."""
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


async def _reap_once(redis_client, previous_misses=None) -> int:
    """The recurring scan waits one refresh interval after an initial miss."""
    from app.queue.jobs import DROP_CLAIM, _queue_marker_key

    misses = set()
    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=GRACE_SECONDS)
    reaped = 0

    async with _async_session_factory() as session:
        result = await session.execute(
            select(Submission).where(
                Submission.status == SubmissionStatus.RUNNING,
                # If started_at is NULL, fall back to created_at via SQL coalesce
                # but SQLAlchemy filtering is cleaner with a simple guard below.
            )
        )
        running = list(result.scalars())

        for sub in running:
            started = _to_naive_utc(sub.started_at or sub.created_at)
            if started is None or started > cutoff:
                continue  # too fresh — wait for heartbeat to land

            key = f"{HEARTBEAT_KEY_PREFIX}{sub.id}"
            try:
                exists = await redis_client.exists(key)
            except Exception:
                if previous_misses is not None:
                    previous_misses.clear()
                logger.warning("reaper: redis EXISTS failed; skipping cycle")
                return reaped

            if exists:
                continue  # worker is alive and heart-beating

            # A Redis restart clears all heartbeats. Give a healthy owner
            # one scan interval to restore its key before revoking its claim.
            identity = (sub.id, sub.run_attempts, started)
            if previous_misses is not None and identity not in previous_misses:
                misses.add(identity)
                continue

            # The worker may have died between its RUNNING commit and marker
            # deletion. Read the token before locking so the normal case
            # requires no Redis I/O under the lock.
            marker_key = _queue_marker_key(sub.id)
            try:
                abandoned_marker = await redis_client.get(marker_key)
            except Exception:
                logger.warning("reaper: failed to read queue marker for %d", sub.id)
                misses.add(identity)
                continue

            # The Redis round trip is outside our lock. A worker (or a second
            # reaper) may already have finished, canceled or restarted this job.
            # Lock only this attempt, and keep the lock through its run updates.
            attempt = sub.run_attempts
            await session.refresh(sub, with_for_update=True)
            if (sub.status != SubmissionStatus.RUNNING or sub.run_attempts != attempt
                    or _to_naive_utc(sub.started_at or sub.created_at) != started):
                await session.commit()
                continue

            if abandoned_marker is not None:
                # Remove it BEFORE committing QUEUED. Otherwise a reaper
                # crash between commit and deletion strands the job again.
                # Bound the exceptional lock hold and retry on the next scan.
                try:
                    await asyncio.wait_for(
                        redis_client.eval(DROP_CLAIM, 1, marker_key, abandoned_marker),
                        timeout=2,
                    )
                except Exception:
                    logger.warning("reaper: failed to remove stale marker for %d", sub.id)
                    await session.commit()  # Release the lock without changing the attempt.
                    misses.add(identity)
                    continue

            runs = await session.scalars(
                select(SubmissionRun).where(SubmissionRun.submission_id == sub.id)
            )
            stuck_runs = worker_crashed(
                sub, list(runs), "Worker process crashed unexpectedly (no heartbeat)"
            )
            await session.commit()
            reaped += 1
            logger.warning("Missing heartbeat for submission %d attempt %d, now %s",
                           sub.id, attempt, sub.status.value)
            if sub.status == SubmissionStatus.QUEUED:
                continue

            # Publish SSE events so any open UI tab updates immediately
            channel = f"submission:{sub.id}:logs"
            for run in stuck_runs:
                payload = {
                    "event": "run_complete",
                    "run_id": run.id,
                    "module_name": run.module_name,
                    "status": run.status.value,
                    "score": None,
                    "passed": run.passed,
                    "metrics": None,
                    "error": run.error,
                }
                try:
                    await redis_client.publish(channel, json.dumps(payload, default=str))
                except Exception:
                    logger.warning("reaper: failed to publish run_complete for run %d", run.id)
            try:
                await redis_client.publish(
                    channel,
                    json.dumps({"event": "done", "status": SubmissionStatus.FAILED.value}),
                )
            except Exception:
                logger.warning("reaper: failed to publish done event for submission %d", sub.id)

    if previous_misses is not None:
        previous_misses.clear()
        previous_misses.update(misses)
    return reaped


async def _recover_orphaned_queued(redis_client) -> int:
    """Re-enqueue QUEUED submissions whose Dramatiq message was lost.

    Redis has no persistence here, so a Redis restart (pod reschedule, OOM,
    image upgrade) wipes the Dramatiq queue. A submission already committed to
    Postgres as QUEUED then loses its message and sits QUEUED forever — the
    RUNNING-reap above never sees it. We detect this per-submission via the
    queue-recovery marker (set at enqueue, cleared when the worker claims the
    job; see app.queue.jobs.QUEUE_MARKER_PREFIX): marker present ⇒ the message
    is still live (or the job is just waiting for a free worker) ⇒ leave it;
    marker absent ⇒ Redis dropped both marker and message ⇒ re-enqueue. Because
    the signal is per-submission, a job that legitimately sits QUEUED for hours
    is never wrongly re-dispatched, and a freshly-enqueued job (marker set with
    its message) is skipped — so this never double-dispatches a healthy job.
    """
    from app.queue.jobs import QUEUE_MARKER_PREFIX, run_submission, CONFIRM_DISPATCH, DROP_CLAIM
    from uuid import uuid4

    now = datetime.utcnow()
    cutoff = now - timedelta(seconds=GRACE_SECONDS)

    async with _async_session_factory() as session:
        result = await session.execute(
            select(Submission.id, Submission.created_at).where(
                Submission.status == SubmissionStatus.QUEUED
            )
        )
        queued = list(result.all())

    recovered = 0
    for sub_id, created_at in queued:
        # Grace window: skip submissions created very recently. The enqueue path
        # commits status=QUEUED and *then* sets the marker, so there is a tiny
        # window where a healthy fresh submission has no marker yet — without
        # this grace the sweep could double-dispatch it. (The marker, not this
        # grace, is what protects long-legitimately-queued jobs.)
        created = _to_naive_utc(created_at)
        if created is not None and created > cutoff:
            continue
        key = f"{QUEUE_MARKER_PREFIX}{sub_id}"
        try:
            has_marker = await redis_client.exists(key)
        except Exception:
            logger.warning("reaper: redis EXISTS failed during queue recovery; skipping cycle")
            return recovered
        if has_marker:
            continue  # message still live, or job genuinely waiting — leave it

        # Claim before sending, via SET NX. The reaper runs in every backend
        # replica, so an unguarded EXISTS-then-send lets two reapers both
        # observe the marker missing and both re-enqueue, running the
        # submission twice concurrently. Only the replica that wins the claim
        # sends. (Re-setting the marker is required either way — it is what
        # stops the next cycle re-dispatching this same job.)
        try:
            # A replica can die before send. Only make the marker permanent
            # after the broker accepted the message.
            token = uuid4().hex
            claimed = await redis_client.set(key, token, nx=True, ex=GRACE_SECONDS)
        except Exception:
            logger.warning("reaper: redis SET NX failed during queue recovery; skipping cycle")
            return recovered
        if not claimed:
            continue  # another replica's reaper is re-enqueuing this one

        try:
            # A healthy worker clears this same marker AFTER committing RUNNING.
            # If it claimed between our initial scan and EXISTS, do not resend.
            async with _async_session_factory() as session:
                status = await session.scalar(select(Submission.status).where(Submission.id == sub_id))
            if status != SubmissionStatus.QUEUED:
                await redis_client.eval(DROP_CLAIM, 1, key, token)
                continue
            logger.warning(
                "Submission %d stuck QUEUED with no Dramatiq message (Redis lost it) — re-enqueuing",
                sub_id,
            )
            await asyncio.to_thread(run_submission.send, sub_id)
            recovered += 1
        except Exception:
            logger.exception("reaper: failed to re-enqueue orphaned submission %d", sub_id)
            # Release the claim, or the marker we just set would look like a
            # live message and this submission would sit QUEUED forever.
            try:
                await redis_client.eval(DROP_CLAIM, 1, key, token)
            except Exception:
                logger.warning("reaper: failed to release claim for submission %d", sub_id)
        else:
            try:
                # PERSIST is a no-op if the worker already removed the marker.
                await redis_client.eval(CONFIRM_DISPATCH, 1, key, token)
            except Exception:
                logger.warning("reaper: failed to persist queue marker for submission %d", sub_id)

    return recovered


async def _reaper_loop(stop_event: asyncio.Event) -> None:
    import redis.asyncio as redis_lib
    redis_client = redis_lib.from_url(settings.REDIS_URL)
    logger.info("Reaper started (interval=%ds, grace=%ds)", REAP_INTERVAL_SECONDS, GRACE_SECONDS)
    previous_misses = set()
    try:
        while not stop_event.is_set():
            try:
                n = await _reap_once(redis_client, previous_misses)
                if n:
                    logger.warning("Reaper reconciled %d crashed submission(s)", n)
            except Exception:
                logger.exception("Reaper cycle failed; will retry")
            try:
                r = await _recover_orphaned_queued(redis_client)
                if r:
                    logger.warning("Reaper re-enqueued %d orphaned QUEUED submission(s)", r)
            except Exception:
                logger.exception("Queue-recovery cycle failed; will retry")
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=REAP_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass
    finally:
        try:
            await redis_client.close()
        except Exception:
            pass
        logger.info("Reaper stopped")


class ReaperHandle:
    """Lifespan helper: start/stop the reaper task."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()

    def start(self) -> None:
        if self._task is not None:
            return
        self._stop.clear()
        self._task = asyncio.create_task(_reaper_loop(self._stop))

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop.set()
        try:
            await asyncio.wait_for(self._task, timeout=5)
        except asyncio.TimeoutError:
            self._task.cancel()
        self._task = None
