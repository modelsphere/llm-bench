"""Exercise collector retention with real snapshots, gzip files and PostgreSQL."""

import json
import os
from itertools import count
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.api import submissions
from app.datasets import builder, service
from app.db.models import (
    Base,
    DatasetBuildStatus,
    ModuleRunStatus,
    ReplayDatasetBuild,
    ReplayDatasetProfile,
    Submission,
    SubmissionRun,
    SubmissionStatus,
    _sync_engine,
    get_sync_session,
)
from app.main import app
from app.queue import jobs
from bench.modules import get_module
from bench.replay_test import dataset_feed
from test_benchmark_group_tags_api import (
    _auth_header,
    _mk_benchmark,
    _mk_user,
    _services_available,
)
from test_dataset_builder import FakeClient

pytestmark = pytest.mark.skipif(not _services_available(), reason="needs test PostgreSQL")


@pytest.fixture
def rolling(tmp_path, monkeypatch):
    Base.metadata.create_all(_sync_engine)
    monkeypatch.setenv("REPLAY_FEED_ROOT", str(tmp_path))
    monkeypatch.setattr(service, "client_for", lambda _: FakeClient())
    monkeypatch.setattr(builder, "measure_load", lambda *a, **kw: None)
    sequence = count(1)
    monkeypatch.setattr(dataset_feed, "new_build_id", lambda _: f"b{next(sequence):02d}")
    name = f"retention-{uuid4().hex[:10]}"
    with get_sync_session() as session:
        profile = ReplayDatasetProfile(
            name=name,
            display_name=name,
            source_url="file:///unused",
            schedule_interval_hours=0,
            keep_builds=1,
            min_retain_hours=1,
            window_hours=1,
            sample_size=5,
            min_records=1,
        )
        session.add(profile)
        session.commit()

    def publish():
        row_id = service.enqueue_build(profile.id)
        service.Collector()._run_one(profile.id, row_id)
        with get_sync_session() as session:
            row = session.get(ReplayDatasetBuild, row_id)
            assert row.status == DatasetBuildStatus.READY, row.error
            # Expire the file's minimum age before the next publication.
            os.utime(row.path, (1, 1))
            return Path(row.path)

    return name, publish


def test_queued_and_retried_replay_keeps_its_snapshot(rolling, monkeypatch):
    name, publish = rolling
    original = publish()
    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
    monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock())
    monkeypatch.setattr(jobs, "enqueue_submission", lambda _: None)
    monkeypatch.setattr(jobs, "_get_redis", Mock())
    with TestClient(app) as client:
        client.headers.update(_auth_header(_mk_user()))
        params = {"dataset_source": "auto", "dataset_profile": name}
        mod = dict(module_name="replay", params_json=params, weight=0, order_index=0)
        created = client.post(
            "/benchmarks/admin/benchmarks",
            json=dict(
                name=name,
                slug=name,
                status="active",
                modules=[mod],
            ),
        )
        assert created.status_code == 201, created.text
        accepted = client.post(
            f"/submissions/benchmarks/{name}/submit",
            json={"endpoint_url": "http://unused.local/v1", "model": "test"},
        )
        assert accepted.status_code == 202, accepted.text
        sid = accepted.json()["id"]

    publish()
    publish()
    assert original.exists()  # No module has started or recorded dataset_resolved yet.
    attempts = []

    def execute(session, submission, modules, endpoint):
        publish()  # Running, but still waiting for this module.
        (mod,) = modules
        run = session.get(SubmissionRun, mod.run_id)
        run.status = ModuleRunStatus.RUNNING
        session.commit()
        cls = get_module(mod.module_name)
        params = jobs._resolve_dataset_feed(
            session,
            run,
            cls,
            cls.ParamsSchema(**mod.params_json),
            mod.module_name,
            mod.dataset,
            submission=submission,
        )
        assert Path(params.dataset_path).samefile(original)
        jobs._release_dataset_pin(sid, run)
        attempts.append(submission.run_attempts)
        if submission.run_attempts == 1:
            # A duplicate delivery cannot take over a live owner.
            jobs.run_submission(sid)
            assert attempts == [1]
            raise RuntimeError("interrupted after opening replay")
        run.status = ModuleRunStatus.DONE
        submission.status = SubmissionStatus.DONE
        session.commit()

    monkeypatch.setattr(jobs, "_run_modules", execute)
    with pytest.raises(RuntimeError, match="interrupted after opening replay"):
        jobs.run_submission(sid)
    with get_sync_session() as session:
        sub = session.get(Submission, sid)
        assert sub.status == SubmissionStatus.QUEUED and sub.run_attempts == 1
        assert session.query(SubmissionRun).filter_by(submission_id=sid).one().status == (
            ModuleRunStatus.PENDING
        )
        assert sub.prior_attempts_json[0]["attempt"] == 1
    publish()  # Retry waits in the queue while the first build is long expired.
    assert original.exists()
    jobs.run_submission(sid)
    assert attempts == [1, 2]
    publish()
    assert not original.exists()


def test_previous_pointer_survives_one_publication_and_failed_lookup(rolling, monkeypatch):
    name, publish = rolling
    first = publish()
    second = publish()
    # A submission may have read the old pointer and not committed yet.
    assert first.exists()

    checked = []

    def unavailable(profile):
        checked.append(Path(dataset_feed.resolve_latest(None, profile).path))
        raise service.PinLookupFailed()

    with monkeypatch.context() as patch:
        patch.setattr(service, "protected_build_ids", unavailable)
        third = publish()
    # The collector looks up live pins after publishing.
    assert checked == [third]
    assert first.exists() and second.exists()
    fourth = publish()
    assert set(dataset_feed.list_build_files(None, name)) == {third, fourth}


@pytest.mark.parametrize("damage", ["truncated", "invalid-count"])
def test_bad_pointer_preserves_files_without_blocking_publication(rolling, damage):
    name, publish = rolling
    first = publish()
    pointer = dataset_feed.profile_dir(None, name) / dataset_feed.POINTER_NAME
    if damage == "truncated":
        pointer.write_text("{")
    else:
        pointer.write_text(json.dumps({**json.loads(pointer.read_text()), "records": "invalid"}))
    second = publish()
    assert first.exists()
    assert Path(dataset_feed.resolve_latest(None, name).path) == second


def test_legacy_run_and_snapshot_references_are_scoped_to_live_submissions(rolling):
    name, _ = rolling
    user = _mk_user()
    benchmark_id = _mk_benchmark(user, [])
    with get_sync_session() as session:
        sub = Submission(
            user_id=user.id,
            benchmark_id=benchmark_id,
            endpoint_model="test",
            endpoint_url="http://unused.local/v1",
            endpoint_api_key_enc="unused",
            status=SubmissionStatus.RUNNING,
        )
        session.add(sub)
        session.flush()
        run = SubmissionRun(
            submission_id=sub.id,
            module_name="replay",
            params_json={
                "dataset_resolved": {"profile": name, "build_id": "legacy"},
            },
        )
        session.add(run)
        session.commit()
        assert service.protected_build_ids(name) == {"legacy"}
        sub.execution_snapshot_json = {
            "modules": [
                {"dataset": None},
                {"dataset": {"profile": name, "build_id": "second"}},
                {"dataset": {"profile": "other", "build_id": "another"}},
                {"dataset": {"frozen": name, "build_id": "unrelated"}},
            ]
        }
        session.commit()
        assert service.protected_build_ids(name) == {"legacy", "second"}
        for status in (
            SubmissionStatus.FAILED,
            SubmissionStatus.CANCELED,
            SubmissionStatus.DONE,
        ):
            sub.status = status
            session.commit()
            assert service.protected_build_ids(name) == set()
