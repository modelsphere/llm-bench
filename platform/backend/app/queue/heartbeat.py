"""Dramatiq middleware: per-submission Redis heartbeats + worker boot/shutdown logs.

A worker process writes a Redis key `worker:submission:<id>` with a TTL of
HEARTBEAT_TTL_SECONDS when it picks up a run_submission task, and re-writes it
every HEARTBEAT_INTERVAL_SECONDS from a daemon thread. If the worker process
dies abruptly (segfault, OOM-kill, signal), the key expires and the backend
reaper reconciles the attempt against the durable retry budget.

The middleware also logs worker-process boot/shutdown so ops can see
auto-restarts in pod stdout.
"""
from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from typing import Optional

import dramatiq
from dramatiq.middleware import Middleware, MiddlewareError, SkipMessage

logger = logging.getLogger(__name__)

HEARTBEAT_TTL_SECONDS = 60
HEARTBEAT_INTERVAL_SECONDS = 20
HEARTBEAT_KEY_PREFIX = "worker:submission:"

_TARGET_ACTOR = "run_submission"

# A redelivery can reuse the same Dramatiq message_id. Compare the entire
# pickup payload (including process and time), atomically with each write.
_REFRESH = """
local owner = redis.call('GET', KEYS[1])
if owner and owner ~= ARGV[1] then return 0 end
redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
return 1
"""
_RELEASE = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


def heartbeat_key(submission_id: int) -> str:
    return f"{HEARTBEAT_KEY_PREFIX}{submission_id}"


class HeartbeatMiddleware(Middleware):
    """Maintains a per-task Redis heartbeat and logs worker lifecycle events."""

    def __init__(self) -> None:
        self._redis = None
        # Each delivery has its own MessageProxy, even when the same message is retried.
        self._tasks: dict[int, tuple[int, threading.Event, threading.Thread, bytes]] = {}
        self._lock = threading.Lock()
        self._hostname = socket.gethostname()

    # ---- redis lazy init ---------------------------------------------------
    def _get_redis(self):
        if self._redis is None:
            import redis
            from app.core.config import settings
            self._redis = redis.from_url(settings.REDIS_URL, decode_responses=False)
        return self._redis

    # ---- worker lifecycle --------------------------------------------------
    def after_worker_boot(self, broker, worker):
        logger.warning(
            "[worker pid=%d host=%s] booted — dramatiq worker process online",
            os.getpid(), self._hostname,
        )

    def before_worker_shutdown(self, broker, worker):
        logger.warning(
            "[worker pid=%d host=%s] shutting down",
            os.getpid(), self._hostname,
        )

    # ---- per-message heartbeat --------------------------------------------
    def before_process_message(self, broker, message):
        if message.actor_name != _TARGET_ACTOR:
            return
        submission_id = _extract_submission_id(message)
        if submission_id is None:
            return

        payload = json.dumps({
            "pid": os.getpid(),
            "host": self._hostname,
            "actor": message.actor_name,
            "message_id": message.message_id,
            "started_at": time.time(),
        }).encode()

        try:
            acquired = self._get_redis().set(
                heartbeat_key(submission_id), payload, ex=HEARTBEAT_TTL_SECONDS, nx=True,
            )
        except Exception:
            logger.warning("heartbeat: failed to set initial key for submission %d", submission_id)
        else:
            if not acquired:
                # The incumbent may still be healthy, or it may have crashed
                # with a live TTL. Don't steal its run or drop the sole recovery
                # message. Defer without consuming a DB attempt or retry budget.
                try:
                    broker.enqueue(message, delay=(HEARTBEAT_TTL_SECONDS + 1) * 1000)
                except Exception as exc:
                    # Dramatiq logs and ignores ordinary before-hook exceptions,
                    # which would otherwise let this duplicate start anyway.
                    raise MiddlewareError("Could not defer duplicate submission") from exc
                raise SkipMessage()

        stop_event = threading.Event()
        thread = threading.Thread(
            target=self._refresh_loop,
            args=(submission_id, stop_event, payload),
            daemon=True,
            name=f"heartbeat-{submission_id}",
        )
        thread.start()
        with self._lock:
            self._tasks[id(message)] = (submission_id, stop_event, thread, payload)

    def after_process_message(self, broker, message, *, result=None, exception=None):
        if message.actor_name != _TARGET_ACTOR:
            return
        with self._lock:
            entry = self._tasks.pop(id(message), None)
        if entry is None:
            return
        submission_id, stop_event, thread, payload = entry
        stop_event.set()
        thread.join(timeout=3)
        try:
            self._get_redis().eval(_RELEASE, 1, heartbeat_key(submission_id), payload)
        except Exception:
            logger.warning("heartbeat: failed to delete key for submission %d", submission_id)

    # ---- internal refresh loop --------------------------------------------
    def _refresh_loop(
        self, submission_id: int, stop_event: threading.Event, payload: bytes
    ) -> None:
        # Restore a key lost on Redis restart. A newer delivery can already
        # own the key, so change it only if absent or still ours.
        key = heartbeat_key(submission_id)
        while not stop_event.wait(timeout=HEARTBEAT_INTERVAL_SECONDS):
            try:
                # A duplicate can briefly hold a new key after a Redis wipe
                # before the DB rejects its claim. Keep checking while our
                # attempt is active, without touching another owner's key.
                self._get_redis().eval(_REFRESH, 1, key, payload, HEARTBEAT_TTL_SECONDS)
            except Exception:
                logger.warning("heartbeat: refresh failed for submission %d", submission_id)


def _extract_submission_id(message: "dramatiq.Message") -> Optional[int]:
    if message.args:
        try:
            return int(message.args[0])
        except (TypeError, ValueError):
            pass
    sid = message.kwargs.get("submission_id") if message.kwargs else None
    if sid is None:
        return None
    try:
        return int(sid)
    except (TypeError, ValueError):
        return None
