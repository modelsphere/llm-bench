"""Video artifacts stay private and backend downloads use a fixed output directory."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from app.api import submissions
from app.core.config import settings
from app.core.video_downloads import proxy_filename
from app.db.models import SubmissionRun, UserRole
from app.queue import jobs
from app.schemas.benchmarks import VideoPreflightParams
from fastapi import FastAPI
from fastapi.testclient import TestClient

from bench.modules import perf_video
from bench.modules.base import ModuleResult
from test_scan_measurements import exercise

BASE = "http://router.local:8080/download/output/"
URL = BASE + "vid_abc123.mp4"
PATH = "/submissions/5/runs/7/videos/"


@pytest.mark.parametrize("last_succeeds", [False, True])
def test_video_measurement_and_private_links_share_one_run(monkeypatch, tmp_path, last_succeeds):
    dataset = tmp_path / "prompts.jsonl"
    dataset.write_text('{"prompt":"first"}\n{"prompt":"second"}\n')
    clock = [0]

    def generate(*args):
        clock[0] += 1
        if last_succeeds and clock[0] == 2:
            return 1000, URL
        raise TimeoutError("Video generation timed out")

    monkeypatch.setattr(perf_video, "_generate", generate)
    monkeypatch.setattr(perf_video, "monotonic", lambda: clock[0])
    monkeypatch.setattr(settings, "VIDEO_DOWNLOAD_BASE_URL", BASE)
    inspect = MagicMock(return_value=3_640_000)
    monkeypatch.setattr(perf_video, "output_pixels", inspect)
    doc = exercise(monkeypatch, tmp_path, "perf_video_t2v", {"dataset_path": str(dataset)}, only=True)
    run, = doc["runs"]
    assert doc["score_total"] is doc["passed"] is run["score"] is run["passed"] is None
    assert URL not in str(run["measurement"]) and URL not in str(run["metrics_json"])
    point, = run["measurement"]["points"]
    readings = {r["id"]: r["value"] for r in point["readings"]}
    if last_succeeds:
        assert inspect.call_args.args[2] == BASE
        assert doc["status"] == run["status"] == "done"
        assert run["videos"][0]["url"] == URL
        assert readings == {"e2e_latency": 1000, "success_rate": 0.5, "video.output_pixel_rate": 1.82}
    else:
        inspect.assert_not_called()
        assert doc["status"] == run["status"] == "failed"
        assert point["reason"] == "all_requests_failed"
        assert readings == {"success_rate": 0}


@pytest.mark.parametrize("module", sorted(VideoPreflightParams.MODULES))
def test_worker_persists_private_links_separately_from_metrics(monkeypatch, module):
    monkeypatch.setattr(settings, "VIDEO_DOWNLOAD_BASE_URL", BASE)
    publish = MagicMock()
    monkeypatch.setattr(jobs, "_publish_run_event", publish)
    run = SubmissionRun(id=7, submission_id=5, module_name=module, params_json={})
    result = ModuleResult(metrics={"e2e_ms": [123]}, video_urls=[URL], error="line 2 failed")
    jobs._complete_run(MagicMock(), run, result, measurement_only=True)
    assert run.metrics_json == {"e2e_ms": [123]}
    assert URL not in str(publish.call_args)
    assert run.point_context_json == {"video_urls": [URL]}
    hidden = submissions._build_run_response(run, redact_secrets=True, only=True)
    assert URL not in hidden.model_dump_json()
    visible = submissions._build_run_response(run, redact_secrets=True, include_videos=True, only=True)
    assert visible.model_dump()["videos"] == [{"url": URL, "proxied": True}]
    run.point_context_json = None
    assert not submissions._build_run_response(run, redact_secrets=False, include_videos=True).videos


def test_only_configured_mp4_files_can_be_fetched(monkeypatch):
    monkeypatch.setattr(settings, "VIDEO_DOWNLOAD_BASE_URL", "")
    assert proxy_filename(URL) is None
    monkeypatch.setattr(settings, "VIDEO_DOWNLOAD_BASE_URL", BASE.rstrip("/"))
    assert proxy_filename(URL) == "vid_abc123.mp4"
    for url in ("https://cdn.test/x.mp4", BASE + "../other.mp4", BASE + "%2fother.mp4",
                BASE + "x.mp4?other", BASE + "x.html", BASE.replace("router.local", "other.local") + "x.mp4"):
        assert proxy_filename(url) is None


@pytest.fixture
def download(monkeypatch):
    monkeypatch.setattr(settings, "VIDEO_DOWNLOAD_BASE_URL", BASE)
    app = FastAPI()
    app.include_router(submissions.router)
    user = SimpleNamespace(id=10, role=UserRole.USER)
    session = AsyncMock()
    session.execute.return_value = MagicMock()
    session.execute.return_value.one_or_none.return_value = (
        10, {"video_urls": ["https://cdn.test/video.mp4", URL]}
    )
    app.dependency_overrides[submissions.get_current_user] = lambda: user
    app.dependency_overrides[submissions.get_async_session] = lambda: session
    requests = []
    responses = []

    async def serve(self, request):
        requests.append(request)
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", serve)
    with TestClient(app, follow_redirects=False) as client:
        yield client, user, requests, responses


def test_download_checks_access_index_and_never_forwards_credentials(download):
    client, user, requests, responses = download
    for i in (-1, 0, 2):
        assert client.get(PATH + str(i)).status_code == 404
    user.id = 11
    assert client.get(PATH + "1").status_code == 403
    assert not requests
    for role in (UserRole.ADMIN, UserRole.USER):
        user.role = role
        responses.append(httpx.Response(200, headers={"content-type": "video/mp4"}, content=b"sample"))
        response = client.get(PATH + "1", headers={"Authorization": "Bearer private"})
        assert response.status_code == 200 and response.content == b"sample"
        assert response.headers["content-disposition"] == 'attachment; filename="vid_abc123.mp4"'
        assert str(requests[-1].url) == URL and "authorization" not in requests[-1].headers
        user.id = 10


@pytest.mark.parametrize("code, expected", [(404, 404), (410, 404), (302, 502), (200, 502)])
def test_expired_invalid_or_redirected_download(download, code, expected):
    client, _, requests, responses = download
    responses.append(httpx.Response(code, headers={"location": "https://other.test/", "content-type": "text/html"}))
    assert client.get(PATH + "1").status_code == expected
    assert len(requests) == 1


@pytest.mark.parametrize("timeout", [True, False])
def test_partial_video_links_stay_private_on_stop(monkeypatch, timeout):
    from threading import Event

    from bench.modules.base import BenchmarkCancelled

    timed_out = Event()
    if timeout:
        timed_out.set()
    run = SubmissionRun(id=7, submission_id=5, module_name="perf_video_t2v", params_json={})
    exc = BenchmarkCancelled()
    exc.partial_result = ModuleResult(error="Canceled", metrics={"e2e_ms": [123]}, video_urls=[URL])
    publish = MagicMock()
    monkeypatch.setattr(jobs, "_publish_run_event", publish)
    jobs._store_partial(run, exc, None, None, None, timed_out)
    jobs._fail_run(MagicMock(), run, "Time limit" if timeout else "Canceled", measurement_only=True)
    assert run.metrics_json == {"e2e_ms": [123]}
    assert run.measurement_json is None and run.score is None and run.passed is None
    assert run.point_context_json == {"video_urls": [URL]}
    assert URL not in str(publish.call_args)
    hidden = submissions._build_run_response(run, redact_secrets=True, only=True)
    assert URL not in hidden.model_dump_json()
