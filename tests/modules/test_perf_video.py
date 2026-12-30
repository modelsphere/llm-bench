import json
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import httpx
import pytest
import yaml

from bench.modules import get_module, perf_video
from bench.modules.base import BenchmarkCancelled, EndpointConfig
from bench.modules.catalog import build_catalog


@pytest.mark.integration
def test_video_smoke_benchmark(mock_endpoint, tmp_path):
    path = Path(__file__).resolve().parents[2] / "benchmarks/video-smoke-v1.yaml"
    benchmark = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert benchmark["measurement_only"] is True
    (spec,) = benchmark["modules"]
    module = get_module(spec["module_name"])
    params = module.ParamsSchema(**spec["params"])
    endpoint = EndpointConfig(f"{mock_endpoint.api_url}/v1", mock_endpoint.model)
    result = module().run(endpoint, params, str(tmp_path))
    assert result.error is None, result.error
    (latency,) = result.metrics["e2e_ms"]
    assert latency >= params.poll_interval * 1000
    (point,) = module.measurement_provider(params, result).points
    (reading,) = point.readings
    assert (reading.id, reading.stat, reading.value) == ("e2e_latency", "mean", latency)


def run_video(monkeypatch, tmp_path, handler, **config):
    client = partial(httpx.Client, transport=httpx.MockTransport(handler))
    monkeypatch.setattr(httpx, "Client", client)
    module = get_module("perf_video_t2v")()
    endpoint = EndpointConfig("https://example.test/v1", "t2v", "test-key")
    return module.run(endpoint, module.ParamsSchema(**config), str(tmp_path))


def test_phanmovie_v3_contract(monkeypatch, tmp_path):
    spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "benchmarks/phanmovie-v3.yaml").read_text())
    (entry,) = spec["modules"]
    module = get_module(entry["module_name"])()
    params = module.ParamsSchema(**{**entry["params"], "poll_interval": 0.001})
    tasks = "/api/v3/contents/generations/tasks"
    calls = []

    def handle(request):
        calls.append((request.method, request.url.path))
        if request.method == "POST":
            assert json.loads(request.content) == {
                "model": "phan-m1",
                "content": [{"type": "text", "text": "A paper boat drifts across a quiet lake."}],
            }
            return httpx.Response(200, json={"success": True, "task_id": "vid_123"})
        if len(calls) == 2:
            return httpx.Response(200, json={"status": "running"})
        return httpx.Response(200, json={"status": "succeeded", "content": {"video_url": "https://cdn.test/v.mp4"}})

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handle)))
    endpoint = EndpointConfig("https://example.test", "phan-m1")
    result = module.run(endpoint, params, str(tmp_path))
    assert not result.error, result.error
    assert calls == [("POST", tasks), ("GET", tasks + "/vid_123"), ("GET", tasks + "/vid_123")]
    assert result.video_urls == ["https://cdn.test/v.mp4"]
    (reading,) = module.measurement_provider(params, result).points[0].readings
    assert (reading.id, reading.stat) == ("e2e_latency", "mean")


def test_phanmovie_recovers_from_disconnected_poll(tmp_path):
    calls = []
    tasks = "/api/v3/contents/generations/tasks"

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def reply(self, data):
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            calls.append((self.command, self.path, self.client_address))
            self.rfile.read(int(self.headers["Content-Length"]))
            self.reply({"task_id": "vid_1"})

        def do_GET(self):
            calls.append((self.command, self.path, self.client_address))
            if len(calls) == 2:
                self.reply({"status": "running"})
            elif len(calls) == 3:
                self.close_connection = True  # Disconnect before sending any response.
            else:
                self.reply({"status": "succeeded", "content": {"video_url": "https://cdn.test/v.mp4"}})

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            spec = yaml.safe_load((Path(__file__).resolve().parents[2] / "benchmarks/phanmovie-v3.yaml").read_text())
            entry, = spec["modules"]
            module = get_module(entry["module_name"])()
            endpoint = EndpointConfig(f"http://127.0.0.1:{server.server_port}", "phan-m1")
            result = module.run(endpoint, module.ParamsSchema(**{**entry["params"], "poll_interval": 0.01}), str(tmp_path))
        finally:
            server.shutdown()
            thread.join()

    assert not result.error, result.error
    assert result.metrics["e2e_mean_ms"] >= 20
    assert [(m, p) for m, p, _ in calls] == [("POST", tasks)] + [("GET", tasks + "/vid_1")] * 3
    assert len({addr for _, _, addr in calls}) == len(calls)


@pytest.mark.parametrize("failure, expected", [
    ("post", ["POST"]),
    ("timeout", ["POST", "GET", "GET", "GET"]),
    ("gateway", ["POST", "GET", "GET", "GET"]),
    ("unauthorized", ["POST", "GET"]),
])
def test_video_retries_only_transient_poll_errors(monkeypatch, tmp_path, failure, expected):
    calls = []

    def handle(request):
        calls.append(request.method)
        if failure == "post":
            raise httpx.RemoteProtocolError("disconnected")
        if request.method == "POST":
            return httpx.Response(202, json={"id": "task"})
        if failure == "gateway":
            return httpx.Response(503)
        if failure == "unauthorized":
            return httpx.Response(401)
        raise httpx.ReadTimeout("timeout")

    result = run_video(monkeypatch, tmp_path, handle, poll_interval=0.001)
    assert result.error and not result.metrics
    assert calls == expected


@pytest.mark.parametrize("cancelled", [True, False])
@pytest.mark.parametrize("gateway_error", [True, False])
def test_poll_retry_respects_original_deadline_and_cancellation(monkeypatch, cancelled, gateway_error):
    cancel = Event()
    calls = []
    now = 0
    monkeypatch.setattr(perf_video, "monotonic", lambda: now)

    def handle(request):
        nonlocal now
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(202, json={"id": "task"})
        if cancelled:
            cancel.set()
        else:
            now = 10
        if gateway_error:
            return httpx.Response(503)
        raise httpx.ReadError("reset")

    with (
        httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(handle)) as client,
        pytest.raises(BenchmarkCancelled if cancelled else TimeoutError),
    ):
        perf_video._generate(client, {}, perf_video.PerfVideoParams(request_timeout=10), cancel)
    assert calls == ["POST", "GET"]


def test_serial_video_latency(monkeypatch, tmp_path):
    path = tmp_path / "samples.jsonl"
    path.write_text('{"prompt":"海浪"}\n\n{"prompt":"雨"}\n', encoding="utf-8")
    calls = []
    now = 0
    monkeypatch.setattr(perf_video, "monotonic", lambda: now)

    def handle(request):
        nonlocal now
        calls.append((request.method, request.url.path))
        assert request.headers["Authorization"] == "Bearer test-key"
        if request.method == "POST":
            prompt = "海浪" if now == 0 else "雨"
            assert json.loads(request.content) == {"model": "t2v", "input": {"text": prompt}}
            now += 1
            return httpx.Response(202, json={"job": {"id": now}})
        if len(calls) == 2:
            return httpx.Response(200, json={"state": "queued"})
        now += 79 if now == 1 else 9
        return httpx.Response(200, json={"state": "done", "out": [{"url": f"https://cdn.test/{now}.mp4?sig=a%2Fb"}]})

    config = {
        "dataset_path": str(path), "submit_path": "/jobs", "status_path": "/tasks/{id}",
        "task_id_field": "job.id", "status_field": "state", "success_status": "done",
        "video_url_field": "out.0.url", "poll_interval": 0.001,
        "request_template": {"model": "{{model}}", "input": {"text": "{{prompt}}"}},
    }
    result = run_video(monkeypatch, tmp_path, handle, **config)
    assert not result.error
    assert calls == [("POST", "/v1/jobs"), ("GET", "/v1/tasks/1"), ("GET", "/v1/tasks/1"),
                     ("POST", "/v1/jobs"), ("GET", "/v1/tasks/81")]
    assert result.metrics == {"e2e_ms": [80000, 10000], "e2e_mean_ms": 45000}
    assert result.video_urls == ["https://cdn.test/80.mp4?sig=a%2Fb", "https://cdn.test/90.mp4?sig=a%2Fb"]
    assert "sig=" not in json.dumps(result.to_dict())
    module = get_module("perf_video_t2v")
    catalog = build_catalog([SimpleNamespace(module_name=module.name, params_json=config, order_index=0)])
    module.measurement_provider(module.ParamsSchema(**config), result).validate_for(catalog, module.name)


@pytest.mark.parametrize("bad_url", ["javascript:bad", "https://user:password@cdn.test/x.mp4", "/relative"])
def test_partial_video_results_keep_only_successful_links(monkeypatch, tmp_path, bad_url):
    path = tmp_path / "samples.jsonl"
    path.write_text('{"prompt":"first"}\n{"prompt":"second"}\n')
    urls = iter(["https://cdn.test/1.mp4", bad_url])

    def handle(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "job"})
        return httpx.Response(200, json={"status": "completed", "url": next(urls)})

    result = run_video(monkeypatch, tmp_path, handle, dataset_path=str(path))
    assert "line 2" in result.error and bad_url not in result.error
    assert result.video_urls == ["https://cdn.test/1.mp4"]
    assert len(result.metrics["e2e_ms"]) == 1


@pytest.mark.parametrize("line", ['{"prompt":" "}', '{"prompt":"a","image_url":"x"}', '[]', '{'])
def test_invalid_prompt_not_sent(monkeypatch, tmp_path, line):
    path = tmp_path / "bad.jsonl"
    path.write_text("\n" + line)
    result = run_video(monkeypatch, tmp_path, lambda req: pytest.fail("unexpected call"), dataset_path=str(path))
    assert "line 2" in result.error and not result.metrics


@pytest.mark.parametrize("status, message", [
    ("failed", "Video task failed"), ("completed", "Missing response field: url"), ("pending", "timed out"),
])
def test_failed_missing_url_or_timed_out(monkeypatch, tmp_path, status, message):
    def handle(request):
        if request.method == "POST":
            return httpx.Response(202, json={"id": "task"})
        return httpx.Response(200, json={"status": status})

    result = run_video(monkeypatch, tmp_path, handle, request_timeout=0.02)
    assert "line 1" in result.error and message in result.error and not result.metrics


@pytest.mark.parametrize("status", [502, 503, 504])
def test_poll_retries_gateway_errors_without_resubmitting(monkeypatch, tmp_path, status):
    requests = []

    def handle(request):
        requests.append((request.method, request.url.path))
        if request.method == "POST":
            return httpx.Response(202, json={"id": "task"})
        if len(requests) == 2:
            return httpx.Response(status)
        return httpx.Response(200, json={"status": "completed", "url": "https://cdn.test/1.mp4"})

    result = run_video(monkeypatch, tmp_path, handle, poll_interval=0.001)
    assert result.video_urls == ["https://cdn.test/1.mp4"]
    assert requests == [("POST", "/v1/videos"), ("GET", "/v1/videos/task"), ("GET", "/v1/videos/task")]


def test_cancel_keeps_only_completed_video_samples(monkeypatch, tmp_path):
    dataset = tmp_path / "items.jsonl"
    dataset.write_text('{"prompt": "Test"}\n' * 2)
    cancel = Event()
    posts = 0

    def handle(request):
        nonlocal posts
        if request.method == "POST":
            posts += 1
            if posts == 2:
                cancel.set()
            return httpx.Response(202, json={"id": "task"})
        return httpx.Response(200, json={"status": "completed", "url": "https://cdn.test/1.mp4"})

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handle)))
    module = get_module("perf_video_t2v")()
    with pytest.raises(BenchmarkCancelled) as canceled:
        module.run(EndpointConfig("https://example.test", "model"),
                   module.ParamsSchema(dataset_path=str(dataset)), str(tmp_path), cancel_event=cancel)
    result = canceled.value.partial_result
    assert result.video_urls == ["https://cdn.test/1.mp4"]
    assert len(result.metrics["e2e_ms"]) == 1 and "e2e_mean_ms" not in result.metrics
    assert result.error and not module.measurement_provider(None, result)
