"""The `service` role: what another platform's account may and may not do.

LLM AutoTune (or any automation) talks to LLMBench as a service account whose
API key the deployment seeds. It needs to create and lock the benchmarks it runs,
create and manage its own rolling-dataset profiles, read and trigger the ones it
pins, and preflight an endpoint before committing a submission. It must not
become an admin by another name: it may not touch a benchmark or a profile
somebody else created, see other people's benchmarks in the admin list, freeze
another account's samples, delete a dataset it did not freeze, or manage users.

Every call here authenticates the way the other platform does — with its API
key, not a website session.

Needs a real test Postgres; skips otherwise.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.auth import create_access_token, generate_api_key, get_password_hash
from app.core.config import settings
from app.db.models import (
    ApiKey,
    Base,
    Benchmark,
    BenchmarkStatus,
    User,
    UserRole,
    get_sync_session,
    is_admin_or_above,
    is_service_or_above,
)
from app.db.models import _async_engine, _sync_engine  # type: ignore
from app.main import app


def _services_available() -> bool:
    try:
        import psycopg2

        psycopg2.connect(settings.DATABASE_URL_SYNC).close()
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _services_available(),
    reason="needs a test Postgres (see tests/conftest.py for the docker one-liner)",
)


@pytest.fixture(scope="module", autouse=True)
def _schema():
    Base.metadata.create_all(_sync_engine)
    try:
        yield
    finally:
        import asyncio

        asyncio.get_event_loop_policy().new_event_loop().run_until_complete(
            _async_engine.dispose()
        )


@pytest.fixture()
def client():
    with TestClient(app) as c:
        yield c


def _mk_user(role: UserRole) -> User:
    suffix = uuid.uuid4().hex[:12]
    s = get_sync_session()
    try:
        u = User(email=f"sr-{suffix}@example.com", username=f"sr_{role.value}_{suffix}",
                 password_hash=get_password_hash("ServiceRolePass1"), role=role)
        s.add(u)
        s.commit()
        s.refresh(u)
        s.expunge(u)
        return u
    finally:
        s.close()


def _key_header(user: User) -> dict[str, str]:
    """An API key for `user`, the credential an automated caller holds."""
    full, prefix, key_hash = generate_api_key()
    s = get_sync_session()
    try:
        s.add(ApiKey(user_id=user.id, name="test", key_prefix=prefix, key_hash=key_hash))
        s.commit()
    finally:
        s.close()
    return {"Authorization": f"Bearer {full}"}


def _jwt_header(user: User) -> dict[str, str]:
    token = create_access_token({"sub": str(user.id), "role": user.role.value})
    return {"Authorization": f"Bearer {token}"}


def _mk_benchmark(creator: User) -> int:
    s = get_sync_session()
    try:
        b = Benchmark(slug=f"sr-{uuid.uuid4().hex[:8]}", name="service role test",
                      status=BenchmarkStatus.ACTIVE, config_hash="abcd1234",
                      created_by_user_id=creator.id)
        s.add(b)
        s.commit()
        return b.id
    finally:
        s.close()


def _new_benchmark_body() -> dict:
    return {
        "slug": f"svc-{uuid.uuid4().hex[:8]}",
        "name": "made by a service account",
        "status": "active",
        "modules": [{"module_name": "case_truncation", "params_json": {},
                     "metric_configs": [], "weight": 0, "order_index": 0}],
    }


# --- the ranking ---------------------------------------------------------------


def test_service_sits_between_user_and_admin():
    assert is_service_or_above(UserRole.SERVICE)
    assert not is_admin_or_above(UserRole.SERVICE)
    assert not is_service_or_above(UserRole.USER)
    assert is_service_or_above(UserRole.ADMIN)


# --- benchmarks: its own, and only its own ------------------------------------------


def test_a_service_account_creates_and_locks_its_own_benchmark(client):
    svc = _mk_user(UserRole.SERVICE)
    headers = _key_header(svc)

    created = client.post("/benchmarks/admin/benchmarks", headers=headers, json=_new_benchmark_body())
    assert created.status_code == 201, created.text
    bid = created.json()["id"]
    assert created.json()["created_by_user_id"] == svc.id

    locked = client.put(f"/benchmarks/admin/benchmarks/{bid}/lock", headers=headers)
    assert locked.status_code == 200 and locked.json()["is_locked"] is True
    assert client.get(f"/benchmarks/admin/benchmarks/{bid}/export", headers=headers).status_code == 200


def test_a_service_account_cannot_touch_someone_elses_benchmark(client):
    admin, svc = _mk_user(UserRole.ADMIN), _mk_user(UserRole.SERVICE)
    theirs = _mk_benchmark(admin)
    headers = _key_header(svc)

    for method, path in (("put", f"/benchmarks/admin/benchmarks/{theirs}/lock"),
                         ("get", f"/benchmarks/admin/benchmarks/{theirs}/export"),
                         ("delete", f"/benchmarks/admin/benchmarks/{theirs}")):
        resp = getattr(client, method)(path, headers=headers)
        assert resp.status_code == 403, (method, path, resp.text)
        assert "only the benchmarks it created" in resp.json()["detail"]
    resp = client.put(f"/benchmarks/admin/benchmarks/{theirs}", headers=headers, json={"name": "mine now"})
    assert resp.status_code == 403


def test_the_admin_list_shows_a_service_account_only_its_own(client):
    admin, svc = _mk_user(UserRole.ADMIN), _mk_user(UserRole.SERVICE)
    theirs, mine = _mk_benchmark(admin), _mk_benchmark(svc)

    listed = client.get("/benchmarks/admin/benchmarks", headers=_key_header(svc)).json()["benchmarks"]
    ids = {b["id"] for b in listed}
    assert mine in ids and theirs not in ids
    # An admin still sees everything, the service account's included.
    all_ids = {b["id"] for b in client.get("/benchmarks/admin/benchmarks",
                                           headers=_jwt_header(admin)).json()["benchmarks"]}
    assert {mine, theirs} <= all_ids


def test_an_ordinary_user_key_still_cannot_manage_benchmarks(client):
    user = _mk_user(UserRole.USER)
    resp = client.post("/benchmarks/admin/benchmarks", headers=_key_header(user), json=_new_benchmark_body())
    assert resp.status_code == 403


def test_group_tags_remain_admin_only(client):
    svc = _mk_user(UserRole.SERVICE)
    resp = client.put("/benchmarks/admin/benchmarks/group-tags", headers=_key_header(svc),
                      json={"assignments": []})
    assert resp.status_code == 403


# --- rolling datasets: its own profiles, never anyone else's ---------------------------


def _profile_body(**overrides) -> dict:
    body = {"name": f"p{uuid.uuid4().hex[:6]}", "display_name": "x",
            "source_type": "victorialogs", "source_url": "http://victorialogs:9428",
            "models": ["glm-5"], "schedule_interval_hours": 0}
    body.update(overrides)
    return body


def test_a_service_account_creates_and_manages_its_own_profiles(client):
    svc = _mk_user(UserRole.SERVICE)
    headers = _key_header(svc)
    assert client.get("/replay-datasets/profiles", headers=headers).status_code == 200
    created = client.post("/replay-datasets/profiles", headers=headers, json=_profile_body())
    assert created.status_code == 201, created.text
    profile = created.json()
    assert profile["created_by_user_id"] == svc.id
    pid = profile["id"]
    edited = client.put(f"/replay-datasets/profiles/{pid}", headers=headers,
                        json={"sample_size": 500, "forwarded_to": ["198.51.100.20"]})
    assert edited.status_code == 200, edited.text
    assert edited.json()["sample_size"] == 500
    assert client.delete(f"/replay-datasets/profiles/{pid}", headers=headers).status_code == 204


def test_a_service_account_cannot_touch_someone_elses_profile(client):
    admin, svc = _mk_user(UserRole.ADMIN), _mk_user(UserRole.SERVICE)
    theirs = client.post("/replay-datasets/profiles", headers=_jwt_header(admin), json=_profile_body())
    assert theirs.status_code == 201, theirs.text
    pid, headers = theirs.json()["id"], _key_header(svc)
    put = client.put(f"/replay-datasets/profiles/{pid}", headers=headers, json={"sample_size": 1})
    assert put.status_code == 403
    assert "collection profiles it created" in put.json()["detail"]
    assert client.delete(f"/replay-datasets/profiles/{pid}", headers=headers).status_code == 403
    assert client.post(f"/replay-datasets/profiles/{pid}/probe", headers=headers,
                       json={"hours": 1}).status_code == 403
    # It may see the frozen datasets, to replay one, and freeze only its own
    # profiles' samples; importing stays an admin's job.
    assert client.get("/replay-datasets/frozen", headers=headers).status_code == 200
    freeze = client.post(f"/replay-datasets/profiles/{pid}/builds/1/freeze", headers=headers,
                         json={"name": "not-mine"})
    assert freeze.status_code == 403 and "collection profiles it created" in freeze.text
    assert client.put("/replay-datasets/frozen/mine", headers=headers,
                      content=b"{}").status_code == 403
    assert client.delete("/replay-datasets/frozen/none-such", headers=headers).status_code == 404


def test_a_service_account_freezes_its_own_profiles_samples(client):
    svc = _mk_user(UserRole.SERVICE)
    headers = _key_header(svc)
    pid = client.post("/replay-datasets/profiles", headers=headers, json=_profile_body()).json()["id"]
    # Past the permission check: there is no such build of its profile.
    missing = client.post(f"/replay-datasets/profiles/{pid}/builds/999999/freeze",
                          headers=headers, json={"name": "mine"})
    assert missing.status_code == 404, missing.text


def test_an_ordinary_user_cannot_create_profiles(client):
    user = _mk_user(UserRole.USER)
    created = client.post("/replay-datasets/profiles", headers=_jwt_header(user), json=_profile_body())
    assert created.status_code == 403


def test_filters_are_tried_and_values_read_before_a_profile_exists(client, tmp_path):
    """The editor's two questions about an unsaved profile: what does it match,
    and which models and backends are there to choose from."""
    from datetime import datetime, timedelta, timezone
    import json

    now = datetime.now(timezone.utc)
    for i, (model, peer) in enumerate([("glm-5", "198.51.100.20:8052")] * 3
                                      + [("qwen3", "198.51.100.21:30000")]):
        ts = now - timedelta(minutes=5 + i)
        day = tmp_path / ts.strftime("%Y-%m-%d")
        day.mkdir(exist_ok=True)
        with (day / f"{ts:%H}.jsonl").open("a") as hour_file:
            hour_file.write(json.dumps({
                "ts": ts.isoformat(), "uri": "/v1/chat/completions",
                "status": 200, "peer": peer, "req_body_truncated": False,
                "req_body": json.dumps({"model": model, "messages": [{"role": "user", "content": "hi"}]}),
                "resp_meta": {"model": model, "usage": {"prompt_tokens": 100}},
            }) + "\n")

    headers = _key_header(_mk_user(UserRole.SERVICE))
    source = {"source_type": "bodylog_files", "source_url": f"file://{tmp_path}"}
    probe = client.post("/replay-datasets/probe", headers=headers,
                        json={**source, "models": ["glm-5"], "forwarded_to": ["198.51.100.20"], "hours": 1})
    assert probe.status_code == 200, probe.text
    assert probe.json()["matched"] == 3 and probe.json()["error"] is None

    models = client.post("/replay-datasets/values", headers=headers,
                         json={**source, "field": "model", "hours": 1}).json()
    assert [v["value"] for v in models["values"]] == ["glm-5", "qwen3"]
    nodes = client.post("/replay-datasets/values", headers=headers,
                        json={**source, "field": "forwarded_to", "models": ["qwen3"], "hours": 1}).json()
    assert [v["value"] for v in nodes["values"]] == ["198.51.100.21:30000"]

    user = _mk_user(UserRole.USER)
    assert client.post("/replay-datasets/values", headers=_jwt_header(user),
                       json={**source, "field": "model"}).status_code == 403


# --- preflight: a service key is accepted, a person's key is not ------------------------


def test_preflight_accepts_a_service_key_and_refuses_a_personal_one(client):
    body = {"endpoint_url": "http://127.0.0.1:9", "model": "m", "api_key": ""}
    svc, user = _mk_user(UserRole.SERVICE), _mk_user(UserRole.USER)
    # Reachability of the endpoint is not the point — the auth gate is. A
    # refused connection still comes back as a 200 report with a failed check.
    assert client.post("/submissions/preflight", headers=_key_header(svc), json=body).status_code == 200
    assert client.post("/submissions/preflight", headers=_key_header(user), json=body).status_code == 403
    assert client.post("/submissions/preflight", headers=_jwt_header(user), json=body).status_code == 200


# --- users: a service account manages nothing about people ---------------------------------


def test_a_service_account_cannot_list_or_promote_users(client):
    svc, victim = _mk_user(UserRole.SERVICE), _mk_user(UserRole.USER)
    headers = _key_header(svc)
    assert client.get("/auth/admin/users", headers=headers).status_code == 403
    assert client.patch(f"/auth/admin/users/{victim.id}/role", headers=headers,
                        json={"role": "admin"}).status_code == 403


def test_only_the_sampling_account_can_release_a_verified_idle_sample(client, tmp_path, monkeypatch):
    import httpx

    from app.api import replay_datasets as api
    from app.db.models import (
        BenchmarkModule, DatasetBuildStatus, ReplayDatasetBuild, Submission, SubmissionStatus,
    )
    from bench.replay_test import dataset_feed

    monkeypatch.setenv("REPLAY_FROZEN_ROOT", str(tmp_path / "frozen"))
    monkeypatch.setattr(api, "collector_base_url", lambda: "")
    data = tmp_path / "build.jsonl"
    data.write_text('{"messages":[]}\n')
    digest = "d" * 64
    owner = _mk_user(UserRole.SERVICE)
    other = _mk_user(UserRole.SERVICE)
    own_headers, other_headers = _key_header(owner), _key_header(other)
    profile = client.post("/replay-datasets/profiles", headers=own_headers,
                          json=_profile_body()).json()
    with get_sync_session() as db:
        build = ReplayDatasetBuild(profile_id=profile["id"], build_id="20260901T110000Z",
                                   records=1, sha256=digest, status=DatasetBuildStatus.READY)
        db.add(build)
        db.commit()
        freeze = f"/replay-datasets/profiles/{profile['id']}/builds/{build.id}/freeze"
        release = {"source_profile": profile["name"], "source_build_id": build.build_id,
                   "sha256": digest}

    async def collector(method, path, *, json):
        assert (method, path) == ("POST", "/freeze")
        # A display name coinciding with another account must not transfer ownership.
        result = dataset_feed.freeze(
            None, json["name"], data, sha256=json["sha256"], records=json["records"],
            source_profile=json["profile"], source_build_id=json["build_id"],
            frozen_by=other.username, frozen_by_user_id=json["frozen_by_user_id"],
        )
        return httpx.Response(201, json={**result.to_meta(), "path": result.path})

    monkeypatch.setattr(api, "_collector_call", collector)
    body = {"name": "managed"}
    url = "/replay-datasets/frozen/managed"
    assert client.post(freeze, headers=other_headers, json=body).status_code == 403
    for _ in range(2):
        frozen = client.post(freeze, headers=own_headers, json=body)
        assert frozen.status_code == 201, frozen.text
        assert frozen.json()["sha256"] == digest
    assert client.delete(url, headers=other_headers).status_code == 403
    assert client.post(url + "/release", headers=other_headers, json=release).status_code == 403
    mismatch = {**release, "sha256": "e" * 64}
    assert client.post(url + "/release", headers=own_headers, json=mismatch).status_code == 409

    created = client.post("/benchmarks/admin/benchmarks", headers=own_headers,
                          json=_new_benchmark_body())
    bid = created.json()["id"]
    with get_sync_session() as db:
        bench = db.get(Benchmark, bid)
        bench.sealed_digest = "a" * 64
        bm = db.query(BenchmarkModule).filter_by(benchmark_id=bid).one()
        bm.params_json = {"dataset_path": frozen.json()["path"]}
        db.commit()
    assert client.delete(url + "?force=true", headers=own_headers).status_code == 409
    assert client.post(url + "/release", headers=own_headers, json=release).status_code == 409
    release["benchmarks"] = [{"id": bid, "digest": "b" * 64}]
    assert client.post(url + "/release", headers=own_headers, json=release).status_code == 409
    release["benchmarks"][0]["digest"] = "a" * 64
    with get_sync_session() as db:
        sub = Submission(
            user_id=owner.id, benchmark_id=bid, endpoint_url="http://model", endpoint_model="test",
            endpoint_api_key_enc="", execution_snapshot_json={
                "modules": [{"dataset": {"frozen": "managed", "sha256": digest}}],
            },
        )
        db.add(sub)
        for state in (SubmissionStatus.QUEUED, SubmissionStatus.RUNNING, SubmissionStatus.QUEUED):
            sub.status = state
            db.commit()
            response = client.post(url + "/release", headers=own_headers, json=release)
            assert response.status_code == 409 and "submission" in response.text
            assert db.get(Benchmark, bid).status == BenchmarkStatus.ACTIVE
            assert dataset_feed.resolve_frozen(None, "managed")
        sub.status = SubmissionStatus.DONE
        db.commit()
        sid = sub.id

    async def abort_archive(session):
        raise api.HTTPException(503, "simulated transaction abort")

    with monkeypatch.context() as patch:
        patch.setattr(api.AsyncSession, "commit", abort_archive)
        response = client.post(url + "/release", headers=own_headers, json=release)
        assert response.status_code == 503 and "transaction abort" in response.text
        assert dataset_feed.resolve_frozen(None, "managed")
        with get_sync_session() as db:
            assert db.get(Benchmark, bid).status == BenchmarkStatus.ACTIVE

    async def collector_down(name):
        # A failed unlink must be retryable with the same request. The
        # archive is already visible from a separate DB transaction.
        with get_sync_session() as db:
            assert db.get(Benchmark, bid).status == BenchmarkStatus.ARCHIVED
        raise api.HTTPException(502, "collector unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(api, "_delete_file", collector_down)
        assert client.post(url + "/release", headers=own_headers, json=release).status_code == 502
        assert dataset_feed.resolve_frozen(None, "managed")

    # A login page from the collector gateway must not become a 204 to the caller.
    with monkeypatch.context() as patch:
        from unittest.mock import AsyncMock

        patch.setattr(api, "collector_base_url", lambda: "http://collector")
        patch.setattr(api, "_collector_call", AsyncMock(return_value=httpx.Response(
            200, text="<html>Sign in</html>",
        )))
        response = client.post(url + "/release", headers=own_headers, json=release)
        assert response.status_code == 502 and "<html>" not in response.text
        assert dataset_feed.resolve_frozen(None, "managed")

    for _ in range(2):
        released = client.post(url + "/release", headers=own_headers, json=release)
        assert released.status_code == 204, released.text
    with get_sync_session() as db:
        assert db.get(Benchmark, bid).status == BenchmarkStatus.ARCHIVED
        assert db.get(Submission, sid).execution_snapshot_json["modules"][0]["dataset"]["sha256"] == digest
    assert not dataset_feed.resolve_frozen(None, "managed")
    assert client.put(f"/benchmarks/admin/benchmarks/{bid}", headers=own_headers,
                      json={"status": "active"}).status_code == 409
    removed = client.delete(f"/replay-datasets/profiles/{profile['id']}", headers=own_headers)
    assert removed.status_code == 204
