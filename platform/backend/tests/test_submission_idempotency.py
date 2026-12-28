"""Benchmark submission receipts survive a lost HTTP response and concurrent retries."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api import submissions
from app.core.config import settings
from app.core.security import decrypt_api_key
from app.db.models import (
    Base, Benchmark, BenchmarkStatus, Submission, SubmissionRun, SubmissionStatus,
    UserRole, _sync_engine, get_sync_session,
)
from app.main import app
from app.queue import jobs
from test_service_role import _key_header, _mk_user, _services_available

pytestmark = pytest.mark.skipif(not _services_available(), reason="requires test PostgreSQL")
BODY = {
    "endpoint_url": "http://endpoint.invalid/v1", "model": "model",
    "api_key": "synthetic-endpoint-credential", "card_type": "3090",
    "cards_per_machine": 2, "machine_count": 1, "source_url": "https://source.invalid/1",
    "extra_params": {"bfcl_concurrency_grid": [1, 2], "expected_measurement_only": True},
}


@pytest.fixture
def setup(monkeypatch):
    Base.metadata.create_all(_sync_engine)
    sent = []
    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
    monkeypatch.setattr(jobs, "enqueue_submission", sent.append)
    with TestClient(app) as client:
        auth = _key_header(_mk_user(UserRole.SERVICE))
        base = "/benchmarks/admin/benchmarks"
        slug = "idem-" + uuid4().hex[:12]
        config = {"measurement_only": True, "modules": [
            {"module_name": "bfcl_v4", "order_index": 0, "params_json": {}},
        ]}
        preview = client.post(base + "/metric-preview", headers=auth, json=config).json()
        data = {**config, "slug": slug, "name": "Idempotency", "status": "active"}
        bench = client.post(base, headers=auth, json=data).json()
        seal = client.put(f"{base}/{bench['id']}/seal", headers=auth, params={
            "expected_config_hash": bench["config_hash"],
            "expected_preview_digest": preview["preview_digest"],
        })
        assert seal.status_code == 200, seal.text
        yield client, f"/submissions/benchmarks/{slug}/submit", auth, sent


def test_capability_and_key_validation_preserve_unkeyed_post(setup):
    client, url, auth, sent = setup
    schema = app.openapi()["paths"]["/submissions/benchmarks/{slug}/submit"]
    for method in ("put", "post"):
        header = next(h for h in schema[method]["parameters"] if h["name"] == "Idempotency-Key")
        assert header["required"] == (method == "put")
    capability = "/submissions/idempotency"
    assert client.get(capability).status_code == 401
    support = client.get(capability, headers=auth)
    assert support.json() == {"supported": True}
    assert support.headers["cache-control"] == "no-store"
    assert client.put(url, headers=auth, json=BODY).status_code == 422
    for bad in ("", "  ", "bad key", "x" * 129):
        for method in ("PUT", "POST"):
            response = client.request(method, url, headers={**auth, "Idempotency-Key": bad}, json=BODY)
            assert response.status_code == 422
            assert not bad.strip() or bad not in response.text
    duplicate = [*auth.items(), ("Idempotency-Key", "one"), ("Idempotency-Key", "two")]
    assert client.put(url, headers=duplicate, json=BODY).status_code == 422
    invalid = client.put(url, headers={**auth, "Idempotency-Key": "sensitive-token"},
                         json={"api_key": BODY["api_key"]})
    assert invalid.status_code == 422
    assert "sensitive-token" not in invalid.text and BODY["api_key"] not in invalid.text
    assert not sent
    ids = [client.post(url, headers=auth, json=BODY).json()["id"] for _ in range(2)]
    assert sent == ids and ids[0] != ids[1]


def test_retries_return_the_original_receipt_after_completion_and_archive(setup, monkeypatch):
    client, url, auth, sent = setup
    key = uuid4().hex
    headers = {**auth, "Idempotency-Key": key}
    original = client.post(url, headers=headers, json=BODY)
    assert original.status_code == 202, original.text
    receipt = original.json()
    assert receipt["measurement_digest"] and receipt["execution_digest"]
    assert sent == [receipt["id"]]
    assert key not in original.text and BODY["api_key"] not in original.text
    with get_sync_session() as db:
        row = db.get(Submission, receipt["id"])
        assert len(row.idempotency_key_digest) == len(row.idempotency_request_mac) == 64
        assert decrypt_api_key(row.endpoint_api_key_enc) == BODY["api_key"]
        assert key not in str(vars(row)) and BODY["api_key"] not in str(vars(row))
        row.status, row.run_attempts, row.finished_at = SubmissionStatus.DONE, 1, datetime.now(UTC).replace(tzinfo=None)
        bench = db.get(Benchmark, receipt["benchmark_id"])
        bench.slug, bench.status, bench.config_hash = "old-" + bench.slug, BenchmarkStatus.ARCHIVED, "changed"
        db.commit()
    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock(side_effect=HTTPException(503)))
    monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock(side_effect=HTTPException(429)))
    reordered = dict(reversed(list(BODY.items())))
    retry = client.put(url, headers=headers, json=reordered)
    assert retry.status_code == 202 and retry.json() == receipt
    assert client.get(f"/submissions/{receipt['id']}", headers=auth).json()["status"] == "done"
    monkeypatch.setattr(settings, "PLATFORM_SECRET_KEY", "rotated")
    assert client.put(url, headers=headers, json=BODY).status_code == 409
    assert sent == [receipt["id"]]


def test_request_identity_is_caller_scoped_and_includes_path_and_body(setup):
    client, url, auth, sent = setup
    key = {"Idempotency-Key": "k" * 128}
    headers = {**auth, **key}
    failed = client.put(url, headers=headers, json={**BODY, "extra_params": {
        **BODY["extra_params"], "expected_benchmark_digest": "0" * 64,
    }})
    assert failed.status_code == 409 and not sent
    original = client.put(url, headers=headers, json=BODY)
    assert original.status_code == 202
    assert client.post(url, headers=headers, json=BODY).json() == original.json()
    other_path = "/submissions/benchmarks/different/submit"
    assert client.post(other_path, headers=headers, json=BODY).status_code == 409
    for change in [
        {"model": "other"}, {"api_key": "other"}, {"endpoint_url": "http://other.invalid"},
        {"cards_per_machine": 1}, {"machine_count": 2}, {"card_type": "H100"},
        {"extra_params": {"bfcl_concurrency_grid": [1, 3], "expected_measurement_only": True}},
        {"source_url": "https://source.invalid/2"}, {"description_detail": "other"},
    ]:
        changed = client.put(url, headers=headers, json={**BODY, **change})
        assert changed.status_code == 409
        assert key["Idempotency-Key"] not in changed.text and BODY["api_key"] not in changed.text
    other = {**_key_header(_mk_user(UserRole.SERVICE)), **key}
    independent = client.put(url, headers=other, json=BODY)
    assert independent.status_code == 202
    assert independent.json()["id"] != original.json()["id"]
    assert sent == [original.json()["id"], independent.json()["id"]]


def test_concurrent_submissions_commit_only_one_job_and_one_run(setup):
    client, url, auth, sent = setup
    gate = Barrier(6)
    headers = {**auth, "Idempotency-Key": uuid4().hex}

    def send(i):
        gate.wait(timeout=10)
        return client.request("PUT" if i % 2 else "POST", url, json=BODY, headers=headers)

    with ThreadPoolExecutor(max_workers=gate.parties) as pool:
        replies = list(pool.map(send, range(gate.parties)))
    assert all(r.status_code == 202 and r.json() == replies[0].json() for r in replies)
    receipt = replies[0].json()
    assert sent == [receipt["id"]]
    with get_sync_session() as db:
        assert db.query(Submission).filter_by(benchmark_id=receipt["benchmark_id"]).count() == 1
        assert db.query(SubmissionRun).filter_by(submission_id=receipt["id"]).count() == 1


def test_disconnect_after_commit_does_not_dispatch_another_job(setup, monkeypatch):
    client, url, auth, sent = setup
    headers = {**auth, "Idempotency-Key": uuid4().hex}

    def disconnect(sid):
        sent.append(sid)
        raise ConnectionResetError("lost response after commit")

    monkeypatch.setattr(jobs, "enqueue_submission", disconnect)
    with pytest.raises(ConnectionResetError):
        client.put(url, headers=headers, json=BODY)
    assert len(sent) == 1
    retry = client.put(url, headers=headers, json=BODY)
    assert retry.status_code == 202 and sent == [retry.json()["id"]]


def test_unmigrated_api_never_advertises_or_accepts_submissions(setup, monkeypatch):
    from app.db import readiness

    client, url, auth, sent = setup
    for mod in (readiness, submissions):
        monkeypatch.setattr(mod, "submission_schema_ready", AsyncMock(return_value=False))
    health = client.get("/health")
    assert health.status_code == 503 and health.json()["detail"] == "submission_schema"
    check = client.get("/submissions/idempotency", headers=auth)
    assert check.status_code == 503 and check.headers["cache-control"] == "no-store"
    assert client.get("/submissions/idempotency").status_code == 401
    headers = {**auth, "Idempotency-Key": uuid4().hex}
    assert client.put(url, headers=headers, json=BODY).status_code == 503
    assert client.post(url, headers=auth, json=BODY).status_code == 503
    assert client.post("/submissions/modules/bfcl_v4/submit", headers=auth, json=BODY).status_code == 503
    assert not sent


def test_capability_checks_the_actual_database_schema(setup):
    from app.db.models import _async_session_factory
    from app.db.readiness import submission_schema_ready

    async def verify():
        async with _async_session_factory() as db:
            assert await submission_schema_ready(db)
            # Shadow production names for this transaction only.
            await db.execute(text("CREATE TEMP TABLE submissions (id integer, user_id integer)"))
            assert not await submission_schema_ready(db)
            await db.execute(text("""
                ALTER TABLE submissions ADD COLUMN idempotency_key_digest varchar(64),
                    ADD COLUMN idempotency_request_mac varchar(64)
            """))
            assert not await submission_schema_ready(db)
            await db.execute(text("""
                CREATE UNIQUE INDEX uq_submissions_user_key
                ON submissions (user_id, idempotency_key_digest)
                WHERE idempotency_key_digest IS NOT NULL
            """))
            assert await submission_schema_ready(db)
            await db.execute(text("ALTER TABLE submissions DROP COLUMN idempotency_request_mac"))
            assert not await submission_schema_ready(db)
            await db.rollback()

    setup[0].portal.call(verify)
