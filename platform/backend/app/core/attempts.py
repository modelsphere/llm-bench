"""Submission transitions shared by the worker and the API reaper.

The caller holds the submission row lock and commits run changes with the
submission. The database attempt counter is authoritative across redeliveries.
"""

from __future__ import annotations

import os
from copy import deepcopy
from datetime import datetime

from app.core.measurements import measurement_only
from app.db.models import ModuleRunStatus, SubmissionStatus


SUBMISSION_MAX_RETRIES = 2
# Total times a worker may START a submission, counted on the row itself
# (submissions.run_attempts) rather than in the broker message. Dramatiq's
# `retries` only covers exception-driven retries; a redelivery after a killed
# worker arrives with retries=0 and would otherwise recycle forever.
SUBMISSION_MAX_ATTEMPTS = int(
    os.getenv("SUBMISSION_MAX_ATTEMPTS", str(SUBMISSION_MAX_RETRIES + 1))
)


def finish_unfinished_runs(submission, runs, error):
    """Preserve completed evidence. A pending module never started."""
    only = measurement_only(submission)
    changed = []
    for run in runs:
        if run.status not in (ModuleRunStatus.PENDING, ModuleRunStatus.RUNNING):
            continue
        pending = run.status == ModuleRunStatus.PENDING
        run.status = ModuleRunStatus.SKIPPED if pending else ModuleRunStatus.FAILED
        run.passed = None if only or pending else False
        run.score = None
        run.error = error
        run.finished_at = submission.finished_at
        changed.append(run)
    return changed


def fail_submission(submission, runs, error):
    submission.status = SubmissionStatus.FAILED
    submission.error = error
    submission.finished_at = datetime.utcnow()
    return finish_unfinished_runs(submission, runs, error)


def reset_attempt(submission, runs):
    """Archive before changing run_attempts, then clear only result fields."""
    if getattr(submission, "execution_snapshot_json", None) and submission.run_attempts:
        # Preserve existing, opaque module output. No result from it enters the next attempt.
        prior = {
            "attempt": submission.run_attempts,
            "status": submission.status.value,
            "error": submission.error,
            "passed": submission.passed,
            "score": submission.score_total,
            "runs": [
                {
                    "id": r.id,
                    "status": r.status.value,
                    "metrics": deepcopy(r.metrics_json),
                    "error": r.error,
                    "artifact_path": r.artifact_path,
                    "passed": r.passed,
                    "score": r.score,
                    "metric_configs": deepcopy(r.metric_configs_json),
                    "measurement": deepcopy(r.measurement_json),
                    "point_context": deepcopy(getattr(r, "point_context_json", None)),
                    "applied_concurrency": r.applied_concurrency,
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                }
                for r in runs
            ],
        }
        submission.prior_attempts_json = [
            *(submission.prior_attempts_json or []),
            prior,
        ]
    for r in runs:
        r.status = ModuleRunStatus.PENDING
        r.started_at = None
        r.finished_at = None
        r.score = None
        r.passed = None
        r.metrics_json = None
        r.measurement_json = None
        r.point_context_json = None
        r.applied_concurrency = None
        if r.module_name == "bfcl_v4":
            frozen_configs = getattr(r, "frozen_metric_configs_json", None)
            if frozen_configs is None:
                # Legacy runs may only have the original snapshot. Preserve it
                # rather than replacing its rules with current benchmark rules.
                frozen_configs = r.metric_configs_json
                r.frozen_metric_configs_json = deepcopy(frozen_configs)
            r.metric_configs_json = deepcopy(frozen_configs)
        else:
            r.metric_configs_json = []
        r.error = None
        r.artifact_path = None
    submission.error = None
    submission.score_total = None
    submission.passed = None
    submission.started_at = None
    submission.finished_at = None


def worker_crashed(submission, runs, error):
    """Queue a clean retry or leave the final failed attempt visible."""
    exhausted = (submission.run_attempts or 0) >= SUBMISSION_MAX_ATTEMPTS
    if exhausted:
        error = f"{error} (giving up after {submission.run_attempts} attempts)"
    changed = fail_submission(submission, runs, error)
    if exhausted:
        return changed
    reset_attempt(submission, runs)
    submission.status = SubmissionStatus.QUEUED
    return []


def legacy_retry(submission):
    """Recognize only crash redeliveries written by a pre-upgrade worker."""
    error = submission.error or ""
    return error == "Worker process crashed unexpectedly (no heartbeat)" or (
        error.startswith("Worker crashed: ") and " (will retry" in error
    )
