"""Exercise real transactions with a private schema in an explicit test database."""

import asyncio
import os
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import sessionmaker

from app.api import submissions
from app.core.attempts import worker_crashed
from app.db import models
from app.queue import jobs
from app.schemas.benchmarks import SubmissionCreate
from bench.tests.functional.replay import ReplayTest
from bench.modules import perf_guidellm_sweep as driver
from test_replay_measurement import aggregate, seal
from test_scan_measurements import AUTO, guide


@pytest.mark.skipif(
    not (
        os.getenv("CI")
        or (os.getenv("TEST_DATABASE_URL_SYNC") and os.getenv("TEST_DATABASE_URL"))
    ),
    reason="requires an explicit test PostgreSQL service",
)
@pytest.mark.parametrize("only", [False, True])
def test_late_worker_cannot_overwrite_new_attempt(monkeypatch, tmp_path, only):
    namespace = "test_measures_" + uuid4().hex
    db = create_engine(
        os.environ["DATABASE_URL_SYNC"],
        connect_args={"options": f"-csearch_path={namespace}"},
    )
    async_db = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={"server_settings": {"search_path": namespace}},
    )
    with db.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {namespace}")
        models.Base.metadata.create_all(connection)
    try:
        factory = sessionmaker(db, expire_on_commit=False)
        monkeypatch.setattr(models, "get_sync_session", factory)
        with factory() as session:
            user = models.User(
                email="demo@example.test", username="demo", password_hash="unused"
            )
            session.add(user)
            for name in ("replay", "perf_guidellm_sweep"):
                session.add(
                    models.TestModule(
                        name=name,
                        display_name=name,
                        description="",
                        params_schema_json={},
                        default_params_json={},
                    )
                )
            session.flush()
            bench = models.Benchmark(
                slug="sample",
                measurement_only=only,
                name="Sample",
                created_by_user_id=user.id,
                config_hash="a",
                status=models.BenchmarkStatus.ACTIVE,
                modules=[
                    models.BenchmarkModule(
                        module_name="perf_guidellm_sweep",
                        weight=0 if only else 0.5,
                        order_index=0,
                        params_json=AUTO,
                    ),
                    *[
                        models.BenchmarkModule(
                            module_name="replay",
                            weight=0 if only else 0.25,
                            order_index=i,
                            params_json=params,
                        )
                        for i, params in enumerate(
                            [{"concurrency": 4}, {"schedule": "timed"}], 1
                        )
                    ],
                ],
            )
            session.add(bench)
            session.flush()
            session.refresh(bench, ["modules"])
            for module in bench.modules:
                session.refresh(module)
            seal(bench)
            session.commit()

        monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
        monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock())
        for name in (
            "enqueue_submission",
            "clear_queue_marker",
            "_publish_run_event",
            "_publish_progress_event",
            "_release_dataset_pin",
        ):
            monkeypatch.setattr(jobs, name, lambda *args: None)
        monkeypatch.setattr(
            "app.queue.log_capture.checkpoint_worker_log", lambda *args: None
        )
        monkeypatch.setattr(
            jobs,
            "_run_modules",
            lambda *args: jobs._run_module_loop(
                *args, [], str(tmp_path), threading.Event()
            ),
        )
        calls = []

        def execute(self):
            ordinal = len(calls) + 1
            calls.append(ordinal)
            if ordinal == 2:
                # A duplicate delivery cannot displace an active owner. Simulate
                # heartbeat loss before dispatching the replacement worker.
                jobs._run_submission_body(receipt.id, retry_attempt=1)
                assert calls == [1, 2]
                with factory() as recovery:
                    row = recovery.get(models.Submission, receipt.id, with_for_update=True)
                    runs = recovery.query(models.SubmissionRun).filter_by(submission_id=row.id).all()
                    worker_crashed(row, runs, "Lost heartbeat")
                    recovery.commit()
                    assert row.status == models.SubmissionStatus.QUEUED
                    assert all(run.measurement_json is None for run in runs)
                jobs._run_submission_body(receipt.id, retry_attempt=1)
            raw = aggregate(tmp_path)
            raw["worker_output"] = ordinal
            return SimpleNamespace(metrics=raw, error=None)

        def probe(endpoint, params, level, duration, *args, log_tag, **kwargs):
            if not calls and ":confirm_" in log_tag:
                return driver._ProbeOutcome(
                    level, duration, error="failed confirmation"
                )
            return driver._ProbeOutcome(
                level, duration, level_metrics=guide(level, level == 1)
            )

        monkeypatch.setattr(driver, "_run_probe", probe)
        monkeypatch.setattr(ReplayTest, "run", execute)
        api = async_sessionmaker(async_db, expire_on_commit=False)

        async def exercise():
            nonlocal receipt
            try:
                async with api() as session:
                    body = SubmissionCreate(
                        endpoint_url="http://localhost/v1", model="m"
                    )
                    receipt = await submissions.submit_benchmark(
                        "sample", body, user, session
                    )
                jobs._run_submission_body(receipt.id)
                async with api() as session:
                    return await submissions.get_submission(receipt.id, user, session)
            finally:
                await async_db.dispose()

        receipt = None
        detail = asyncio.run(exercise())
        assert detail.measurement_digest == receipt.measurement_digest
        assert detail.status == "done" and detail.attempt == 2
        assert calls == [1, 2, 3, 4]
        auto, *replays = detail.runs
        assert detail.measurement_only == receipt.measurement_only == only
        if only:
            assert detail.score_total is detail.passed is None
            assert all(r.passed is r.score is r.native_report is None for r in detail.runs)
            assert all(not r.metric_configs_json for r in detail.runs)
        else:
            assert auto.native_report.reported_point_id == 3
        assert auto.measurement["extension"]["final_confirmation_point_id"] == 3
        assert set(auto.point_diagnostics) == {"1", "2", "3"}
        assert [run.metrics_json["worker_output"] for run in replays] == [3, 4]
        assert [run.measurement["points"][0]["axes"] for run in replays] == [
            {"concurrency": 4},
            {},
        ]
        with factory() as session:
            (prior,) = session.get(models.Submission, receipt.id).prior_attempts_json
        assert prior["attempt"] == 1
        previous = {run["id"]: run for run in prior["runs"]}
        if only:
            assert "reported_point_id" not in previous[auto.id]["point_context"]
        else:
            assert previous[auto.id]["point_context"]["reported_point_id"] == 1
        assert (
            previous[auto.id]["measurement"]["extension"]["final_confirmation_point_id"]
            is None
        )
        assert len(previous[auto.id]["point_context"]["point_diagnostics"]) == 4
        assert previous[replays[0].id]["measurement"] == replays[0].measurement
        assert previous[replays[0].id]["metrics"]["worker_output"] == 1
        assert previous[replays[1].id]["measurement"] is None
    finally:
        with db.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA {namespace} CASCADE")
        db.dispose()
