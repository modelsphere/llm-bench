"""Measure real MP4s from a separate, local output server."""

import logging
import shutil
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import httpx
import pytest

from bench.modules import perf_video, video_output
from bench.modules.base import BenchmarkCancelled, EndpointConfig


def mp4(path, size, frames, *, fragmented=False):
    if not (shutil.which("ffmpeg") and shutil.which("ffprobe")):
        pytest.skip("requires ffmpeg and ffprobe")
    subprocess.run([
        "ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", f"color=black:s={size}:r=24",
        "-frames:v", str(frames), "-c:v", "mpeg4", "-threads", "1",
        *(["-movflags", "frag_keyframe+empty_moov"] if fragmented else []), str(path),
    ], check=True)
    return path.read_bytes()


@pytest.mark.parametrize("damaged", [False, True])
def test_throughput_uses_complete_mp4s_after_all_attempts(monkeypatch, tmp_path, caplog, damaged):
    outputs = {
        "/out/private1.mp4": mp4(tmp_path / "a.mp4", "64x32", 5),
        "/out/private3.mp4": mp4(tmp_path / "b.mp4", "80x48", 9, fragmented=True),
    }
    if damaged:
        outputs["/out/private3.mp4"] = b"invalid"
    clock, events, auth = [0], [], []
    caplog.set_level(logging.INFO)
    monkeypatch.setattr(perf_video, "monotonic", lambda: clock[0])

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            events.append(self.path)
            auth.append(self.headers.get("Authorization"))
            clock[0] += 500  # Must not affect either timing metric.
            self.send_response(200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(outputs[self.path])))
            self.end_headers()
            self.wfile.write(outputs[self.path])

        def log_message(self, *args):
            pass

    def generate(request):
        if request.method == "POST":
            assert request.headers["authorization"] == "Bearer test-key"
            events.append("submit")
            return httpx.Response(202, json={"id": events.count("submit")})
        task = int(request.url.path.rsplit("/", 1)[1])
        clock[0] += [60, 20, 120][task - 1]
        events.append("poll")
        if task == 2:
            return httpx.Response(200, json={"status": "failed"})
        return httpx.Response(200, json={
            "status": "completed", "url": f"{base}private{task}.mp4",
            "width": 1000, "height": 1000, "frames": 1000, "elapsed": 1000,
        })

    # Only generation is mocked. The worker performs real HTTP downloads and probes.
    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: client(transport=httpx.MockTransport(generate), **kw))
    dataset = tmp_path / "video.jsonl"
    dataset.write_text('{"prompt":"test"}\n' * 3)
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        base = f"http://127.0.0.1:{server.server_port}/out/"
        monkeypatch.setenv("VIDEO_DOWNLOAD_BASE_URL", base)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            module = perf_video.PerfVideoModule()
            params = module.ParamsSchema(dataset_path=str(dataset))
            result = module.run(EndpointConfig("https://example.test", "video", "test-key"), params, str(tmp_path))
        finally:
            server.shutdown()
            thread.join()

    assert not result.error
    assert events == ["submit", "poll"] * 3 + list(outputs)
    assert auth == [None, None]
    assert "private1.mp4" not in caplog.text and "private3.mp4" not in caplog.text
    assert result.metrics["generation_wall_s"] == 200
    assert result.metrics["e2e_ms"] == [60_000, 120_000]
    assert result.video_urls == [base + "private1.mp4", base + "private3.mp4"]
    latency, success, rate = module.measurement_provider(params, result).points[0].readings
    assert latency.value == 90_000 and success.value == 2 / 3
    if damaged:
        assert rate.value is None and rate.reason == "insufficient_coverage"
    else:
        assert rate.value == pytest.approx((64 * 32 * 5 + 80 * 48 * 9) / 1e6 / 200)


@pytest.mark.parametrize("failure", ["redirect", "size", "mime", "timeout", "untrusted", "probe", "cancel"])
def test_inspection_errors_and_cancellation(monkeypatch, tmp_path, failure):
    base = "https://trusted.test/out/"
    monkeypatch.setenv("VIDEO_DOWNLOAD_BASE_URL", base)
    monkeypatch.setattr(video_output.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(video_output, "MAX_VIDEO_BYTES", 4)
    cancel = Event()
    requests = []

    def serve(self, request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("timed out")
        if failure == "cancel":
            cancel.set()
        headers = {"Content-Type": "text/html" if failure == "mime" else "video/mp4",
                   "Location": "https://other.test/"}
        return httpx.Response(302 if failure == "redirect" else 200, headers=headers,
                              content=b"12345" if failure == "size" else b"123")

    def probe(*args, **kwargs):
        assert failure == "probe"
        raise FileNotFoundError("ffprobe unavailable")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", serve)
    monkeypatch.setattr(video_output.subprocess, "Popen", probe)
    if failure == "cancel":
        with pytest.raises(BenchmarkCancelled):
            video_output.output_pixels([base + "a.mp4"], cancel)
    else:
        url = "https://other.test/a.mp4" if failure == "untrusted" else base + "a.mp4"
        assert video_output.output_pixels([url], cancel) is None
    assert len(requests) == (0 if failure == "untrusted" else 1)
    assert not list(tmp_path.iterdir())
