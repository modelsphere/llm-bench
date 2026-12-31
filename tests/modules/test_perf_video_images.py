import base64
import json
from functools import partial
from pathlib import Path
from threading import Event
from zipfile import ZipFile

import httpx
import pytest
import yaml
from pydantic import ValidationError

from bench.examples.video_zips import main
from bench.modules import get_module, perf_video, video_dataset
from bench.modules.base import BenchmarkCancelled, EndpointConfig

TASKS = "/api/v3/contents/generations/tasks"


@pytest.mark.parametrize("mode", ["flf2v", "r2v"])
def test_nested_api_with_data_uris_and_read_only_post_status(monkeypatch, tmp_path, inputs, mode):
    module = get_module("perf_video_" + mode)()
    row = {"prompt": 'a "literal" {{model}}'}
    template = {"engine": "{{model}}", "inputs": {"caption": "{{prompt}}"},
                "options": {"duration": 8, "fps": 25, "resolution": "720p", "audio": False}}
    if mode == "flf2v":
        row.update(first_frame={"base64": inputs[0]}, last_frame={"base64": inputs[1]})
        template["inputs"]["frames"] = ["{{first_frame}}", "{{last_frame}}"]
        expected = inputs
    else:
        expected = inputs * 3
        row["reference_images"] = [{"base64": img} for img in expected]
        template["inputs"]["frames"] = "{{reference_images}}"
    path = tmp_path / "custom.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr("dataset.jsonl", json.dumps(row))
    params = module.ParamsSchema(
        dataset_path=str(path), submit_path="/create", status_path="/query",
        request_template=template, status_template={"query": {"job": "{{id}}"}},
        image_encoding="data_uri", task_id_field="data.job", status_field="state.code",
        success_status="ready", failure_statuses=["aborted"], video_url_field="files.0.src",
        poll_interval=0.001,
    )
    calls = []
    task_id = 42 if mode == "r2v" else "video/1"

    def handle(request):
        assert request.method == "POST"
        assert request.headers["content-type"] == "application/json"
        calls.append(request.url.path)
        body = json.loads(request.content)
        if request.url.path == "/v2/create":
            assert body == {
                "engine": "another-model",
                "inputs": {"caption": row["prompt"], "frames": ["data:image/png;base64," + x for x in expected]},
                "options": template["options"],
            }
            return httpx.Response(202, json={"data": {"job": task_id}})
        assert body == {"query": {"job": task_id}}
        if len(calls) == 2:
            return httpx.Response(503)
        return httpx.Response(200, json={"state": {"code": "ready"}, "files": [{"src": "https://cdn.test/movie"}]})

    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handle)))
    result = module.run(EndpointConfig("https://example.test/v2", "another-model"), params, str(tmp_path))
    assert not result.error, result.error
    assert calls == ["/v2/create", "/v2/query", "/v2/query"]
    assert result.video_urls == ["https://cdn.test/movie"]


@pytest.mark.parametrize("mode,override", [
    ("t2v", {"request_template": {"prompt": "{{missing}}"}}),
    ("t2v", {"request_template": {"prompt": "{{prompt}}", "extra": {"api_key": "forbidden"}}}),
    ("t2v", {"status_path": "/query"}),
    ("t2v", {"status_template": {"job": "{{model}}"}}),
    ("t2v", {"request_template": {"prompt": "{{prompt}}", "parts": [{"$each": "reference_images"}]}}),
    ("flf2v", {"request_template": {"frame": "{{first_frame}}"}}),
    ("flf2v", {"image_encoding": "url"}),
    ("r2v", {"request_template": {"prompt": "{{prompt}}", "images": [{"$each": "reference_images", "item": 1}]}}),
    ("r2v", {"max_reference_images": 0}),
])
def test_invalid_api_mapping_rejected_by_schema(mode, override):
    with pytest.raises(ValidationError):
        get_module("perf_video_" + mode).ParamsSchema(**override)


@pytest.fixture
def inputs(tmp_path):
    main(tmp_path)
    with ZipFile(tmp_path / "first-last-v1.zip") as archive:
        return [base64.b64encode(archive.read(f"images/{key}.png")).decode() for key in ("first", "last")]


def run(monkeypatch, tmp_path, mode, handler, *, progress=lambda *_: None, cancel=None, model="phan-m1"):
    spec = Path(__file__).resolve().parents[2] / f"benchmarks/phanmovie-{mode}-v1.yaml"
    config = yaml.safe_load(spec.read_text())
    assert config["measurement_only"]
    entry, = config["modules"]
    cls = get_module(entry["module_name"])
    assert not cls.accepts_concurrency_override()
    params = cls.ParamsSchema(**entry["params"])
    monkeypatch.delenv("VIDEO_DOWNLOAD_BASE_URL", raising=False)
    params.dataset_path = str(tmp_path / ("first-last-v1.zip" if mode == "frames" else "msr-v1.zip"))
    monkeypatch.setattr(httpx, "Client", partial(httpx.Client, transport=httpx.MockTransport(handler)))
    return cls().run(EndpointConfig("https://example.test", model), params, str(tmp_path), progress, cancel)


def success(request):
    if request.method == "POST":
        assert request.url.path == TASKS
        return httpx.Response(200, json={"task_id": "t"})
    assert request.method == "GET" and request.url.path == TASKS + "/t"
    return httpx.Response(200, json={"status": "succeeded", "content": {"video_url": "https://cdn.test/a.mp4"}})


@pytest.mark.parametrize("mode", ["frames", "msr"])
def test_timing_and_serial_requests(tmp_path, inputs, monkeypatch, mode):
    clock = [0]
    real_image = video_dataset._image
    requests = []
    progress = []

    def encode(*args):
        clock[0] += 10
        return real_image(*args)

    def handler(request):
        requests.append(request.method)
        clock[0] += 1 if request.method == "POST" else 3
        if request.method == "POST":
            body = json.loads(request.content)
            assert body["model"] == "phan-m1" and "background_image" not in body
            text, *images = body["content"]
            assert text["type"] == "text"
            assert all(block["type"] == "image_url" for block in images)
            roles = [block["role"] for block in images]
            if mode == "frames":
                assert roles == ["first_frame", "last_frame"]
                assert [block["image_url"]["url"] for block in images] == inputs
            else:
                assert roles == ["reference_image", "background_image"]
        return success(request)

    monkeypatch.setattr(video_dataset, "_image", encode)
    monkeypatch.setattr(perf_video, "monotonic", lambda: clock[0])
    result = run(monkeypatch, tmp_path, mode, handler, progress=lambda x, _: progress.append(x))
    assert not result.error, result.error
    assert progress == [1] and requests == ["POST", "GET"] and clock[0] == 24
    assert result.metrics == {
        "e2e_mean_ms": 4000, "e2e_ms": [4000], "generation_wall_s": 4, "output_mpix_s": None,
        "attempted_requests": 1, "successful_requests": 1, "error_requests": 0, "uptime": 1,
    }
    assert result.video_urls == ["https://cdn.test/a.mp4"]
    module = get_module("perf_video_flf2v" if mode == "frames" else "perf_video_r2v")
    point, = module.measurement_provider(module.ParamsSchema(), result).points
    assert [(r.id, r.value) for r in point.readings] == [
        ("e2e_latency", 4000), ("success_rate", 1), ("video.output_pixel_rate", None),
    ]


def test_msr_subject_order_and_background_control(monkeypatch, inputs, tmp_path):
    rows = [
        {"prompt": "Image1 meets Image2", "reference_images": [{"base64": i} for i in reversed(inputs)]},
        {"prompt": "Image1", "reference_images": [{"base64": inputs[0]}]},
        {"prompt": "Zoom out", "background_image": {"base64": inputs[1]}},
    ]
    with ZipFile(tmp_path / "msr-v1.zip", "w") as archive:
        archive.writestr("dataset.jsonl", "\n".join(map(json.dumps, rows)))
    bodies, progress = [], []
    clock = [0]
    monkeypatch.setattr(perf_video, "monotonic", lambda: clock[0])

    def handler(request):
        if request.method == "POST":
            bodies.append(json.loads(request.content))
            return success(request)
        clock[0] += len(bodies)
        return httpx.Response(200, json={"status": "succeeded",
                                         "content": {"video_url": f"https://cdn.test/{len(bodies)}.mp4"}})

    result = run(monkeypatch, tmp_path, "msr", handler, progress=lambda x, _: progress.append(x))
    assert not result.error and len(bodies) == 3
    assert [b.get("background_image") for b in bodies] == ["skipped", "skipped", None]
    assert bodies[0]["content"][0]["text"] == rows[0]["prompt"]
    assert [i["image_url"]["url"] for i in bodies[0]["content"][1:]] == inputs[::-1]
    assert bodies[2]["content"][1]["role"] == "background_image"
    assert result.metrics["e2e_ms"] == [1000, 2000, 3000]
    assert result.metrics["e2e_mean_ms"] == 2000
    assert result.metrics["generation_wall_s"] == 6 and result.metrics["uptime"] == 1
    assert result.video_urls == [f"https://cdn.test/{i}.mp4" for i in (1, 2, 3)]
    assert 0 < progress[0] < progress[1] < progress[2] == 1


def test_partial_results_and_no_prompt(monkeypatch, tmp_path, inputs):
    row = {"first_frame": {"base64": inputs[0]}, "last_frame": {"base64": inputs[1]}}
    with ZipFile(tmp_path / "first-last-v1.zip", "w") as archive:
        archive.writestr("dataset.jsonl", json.dumps(row) + "\n\n{}\n")

    def handler(request):
        if request.method == "POST":
            assert [b["role"] for b in json.loads(request.content)["content"]] == ["first_frame", "last_frame"]
        return success(request)

    result = run(monkeypatch, tmp_path, "frames", handler)
    assert "line 3: missing first_frame" in result.error
    assert result.video_urls == ["https://cdn.test/a.mp4"]
    assert len(result.metrics["e2e_ms"]) == 1 and "e2e_mean_ms" not in result.metrics


def test_frames_file_then_inline_poll_retry_and_timeout(monkeypatch, tmp_path, inputs):
    path = tmp_path / "first-last-v1.zip"
    with ZipFile(path) as archive:
        files = {k: archive.read(k) for k in archive.namelist()}
    inline = {"first_frame": {"base64": inputs[1]}, "last_frame": {"base64": inputs[0]}}
    files["dataset.jsonl"] += json.dumps(inline).encode()
    with ZipFile(path, "w") as archive:
        for key, value in files.items():
            archive.writestr(key, value)
    clock, requests = [0], []
    read = video_dataset._image

    def encode(*args):
        clock[0] += 1
        return read(*args)

    def handler(request):
        requests.append(request.method)
        if request.method == "POST":
            blocks = json.loads(request.content)["content"]
            actual = [item["image_url"]["url"] for item in blocks if item["type"] == "image_url"]
            assert actual == (inputs if len(requests) == 1 else inputs[::-1])
        elif len(requests) == 2:
            raise httpx.ReadError("dropped poll")
        else:
            clock[0] += 135 if len(requests) == 3 else 601
        return success(request)

    monkeypatch.setattr(video_dataset, "_image", encode)
    monkeypatch.setattr(perf_video, "monotonic", lambda: clock[0])
    cancel = Event()
    monkeypatch.setattr(cancel, "wait", lambda _: None)
    result = run(monkeypatch, tmp_path, "frames", handler, cancel=cancel)
    assert requests == ["POST", "GET", "GET", "POST", "GET"]
    assert not result.error
    assert result.metrics == {
        "e2e_ms": [135000], "e2e_mean_ms": 135000, "generation_wall_s": 738, "output_mpix_s": None,
        "attempted_requests": 2, "successful_requests": 1, "error_requests": 1, "uptime": 0.5,
    }
    assert result.video_urls == ["https://cdn.test/a.mp4"]


def test_reject_before_post(monkeypatch, tmp_path, inputs):
    def reject(_):
        pytest.fail("unexpected API call")

    cancel = Event()
    cancel.set()
    with pytest.raises(BenchmarkCancelled):
        run(monkeypatch, tmp_path, "frames", reject, cancel=cancel)
    monkeypatch.setattr(perf_video, "MAX_REQUEST_BYTES", sum(map(len, inputs)) + 1)
    assert "line 1: encoded request" in run(monkeypatch, tmp_path, "frames", reject).error
    (tmp_path / "msr-v1.zip").write_bytes(b"bad")
    assert "msr-v1.zip" in run(monkeypatch, tmp_path, "msr", reject).error


def test_frames_cancel_keeps_completed_samples(monkeypatch, tmp_path, inputs):
    row = {"first_frame": {"base64": inputs[0]}, "last_frame": {"base64": inputs[1]}}
    with ZipFile(tmp_path / "first-last-v1.zip", "w") as archive:
        archive.writestr("dataset.jsonl", (json.dumps(row) + "\n") * 2)
    cancel = Event()
    with pytest.raises(BenchmarkCancelled) as canceled:
        run(monkeypatch, tmp_path, "frames", success, progress=lambda *_: cancel.set(), cancel=cancel)
    result = canceled.value.partial_result
    assert result.video_urls == ["https://cdn.test/a.mp4"]
    assert len(result.metrics["e2e_ms"]) == 1 and "e2e_mean_ms" not in result.metrics
    assert result.error
