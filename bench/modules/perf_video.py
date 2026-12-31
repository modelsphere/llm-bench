"""Measure serial video requests, then inspect the delivered MP4s outside the timed window."""

import json
import logging
import zipfile
import zlib
from pathlib import Path
from statistics import fmean
from threading import Event
from time import monotonic
from typing import Any, ClassVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, Field, model_validator

from bench.modules.base import (
    BenchmarkCancelled,
    MetricConfig,
    MetricDescriptor,
    ModuleResult,
    TestModule,
    _noop_progress,
)
from bench.modules.point_metrics import reading, single_point
from bench.modules.video_dataset import MAX_REQUEST_BYTES, Encoding, Mode, video_samples
from bench.modules.video_output import output_pixels
from bench.modules.video_template import request_body, status_body, validate_template

logger = logging.getLogger(__name__)
_POLL_RETRIES = 2
_PIXEL_RATE = "video.output_pixel_rate"


def _video_client(endpoint):
    headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
    # A poll can land exactly as the server expires an idle connection.
    return httpx.Client(base_url=endpoint.api_url, headers=headers, limits=httpx.Limits(max_keepalive_connections=0))


def _template(default: dict, fields: str):
    return Field(
        default,
        description=f"JSON request body. Placeholders: {fields}. Add fixed API parameters here. Never include secrets.",
        json_schema_extra={"x-json-editor": True},
    )


class PerfVideoParams(BaseModel, str_min_length=1, str_strip_whitespace=True, allow_inf_nan=False):
    mode: ClassVar[Mode] = "t2v"
    dataset_path: str = Field("bench/examples/video.jsonl", pattern=r"\.jsonl(\.gz)?$",
                              description='One JSON object per line: {"prompt": "a text description"}')
    submit_path: str = Field("/videos", pattern=r"^/[^/]", description="POST path relative to the endpoint.")
    status_path: str = Field("/videos/{id}", pattern=r"^/[^/]",
                             description="Status path relative to the endpoint. {id} is the URL-encoded task ID.")
    request_template: dict[str, Any] = _template(
        {"model": "{{model}}", "prompt": "{{prompt}}"}, "{{model}}, {{prompt}}",
    )
    status_template: dict[str, Any] = Field(
        default={},
        description='Leave {} for GET. For a read-only POST query, supply a body such as {"job": "{{id}}"}.',
        json_schema_extra={"x-json-editor": True},
    )
    task_id_field: str = "id"
    status_field: str = "status"
    success_status: str = "completed"
    failure_statuses: list[str] = ["failed", "canceled", "cancelled"]
    video_url_field: str = Field("url", description="Dot path, e.g. data.outputs.0.url")
    poll_interval: float = Field(2, gt=0, description="Seconds between status checks.")
    request_timeout: float = Field(600, gt=0, description="Total seconds per video, including polling.")

    @model_validator(mode="after")
    def validate_mapping(self):
        validate_template(self.request_template, self.mode)
        if self.status_template:
            validate_template(self.status_template, "status")
        elif "{id}" not in self.status_path:
            raise ValueError("GET status_path must contain {id}")
        if any(c in self.status_path.replace("{id}", "") for c in "{}"):
            raise ValueError("Only {id} is allowed in status_path")
        if self.success_status in self.failure_statuses:
            raise ValueError("Success and failure statuses must be distinct")
        for path in (self.task_id_field, self.status_field, self.video_url_field):
            if not all(path.split(".")):
                raise ValueError("Response paths must not contain empty keys")
        return self


class ImageVideoParams(PerfVideoParams):
    image_encoding: Encoding = Field("base64", description="Raw Base64 or a data URI with the detected image MIME type.")


class FirstLastFrameParams(ImageVideoParams):
    mode = "flf2v"
    dataset_path: str = Field(
        "/app/dataset/video/first-last-v1.zip", pattern=r"\.zip$",
        description="Shared ZIP with dataset.jsonl, first_frame, last_frame and optional prompts.",
    )
    request_template: dict[str, Any] = _template(
        {"model": "{{model}}", "prompt": "{{prompt}}", "first_frame": "{{first_frame}}", "last_frame": "{{last_frame}}"},
        "{{model}}, {{prompt}}, {{first_frame}}, {{last_frame}}",
    )


class ReferenceVideoParams(ImageVideoParams):
    mode = "r2v"
    dataset_path: str = Field(
        "/app/dataset/video/msr-v1.zip", pattern=r"\.zip$",
        description="Shared ZIP with dataset.jsonl, prompts, reference_images and/or background_image.",
    )
    request_template: dict[str, Any] = _template(
        {"model": "{{model}}", "prompt": "{{prompt}}", "reference_images": "{{reference_images}}",
         "background_image": "{{background_image}}"},
        "{{model}}, {{prompt}}, {{reference_images}}, {{background_image}}",
    )
    max_reference_images: int = Field(16, ge=1, le=64, description="Maximum ordered subjects, excluding the background.")


def _field(data, path):
    try:
        for key in path.split("."):
            data = data[int(key)] if isinstance(data, list) else data[key]
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError(f"Missing response field: {path}") from None
    if type(data) not in (str, int) or not str(data).strip():
        raise ValueError(f"Invalid response field: {path}")
    return data


def _encode_request(body):
    # Serialize exactly once, before timing. The byte limit includes the template
    # and any data URI prefixes, not only the encoded image data.
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode()
    if len(payload) > MAX_REQUEST_BYTES:
        raise ValueError("encoded request exceeds 32 MiB")
    return payload


class _VideoConfigError(ValueError):
    """A request cannot succeed with the current endpoint settings."""


def _generate(client, payload, params, cancel):
    start = monotonic()

    def elapsed():
        if cancel.is_set():
            raise BenchmarkCancelled()
        seconds = monotonic() - start
        if seconds >= params.request_timeout:
            raise TimeoutError("Video generation timed out")
        return seconds

    def http_timeout():
        # Keep individual HTTP calls bounded so a worker can still honor cancellation.
        return min(60, params.request_timeout - elapsed())

    def wait_for_poll():
        cancel.wait(min(params.poll_interval, params.request_timeout - elapsed()))

    # A lost response to POST does not mean the server didn't create a job.
    response = client.post(params.submit_path, content=payload, headers={"Content-Type": "application/json"},
                           timeout=http_timeout())
    if response.status_code == 404:
        raise _VideoConfigError("HTTP 404 on submit")
    task_id = _field(response.raise_for_status().json(), params.task_id_field)
    path = params.status_path.replace("{id}", quote(str(task_id), safe=""))
    query = status_body(params.status_template, task_id) if params.status_template else None
    while True:
        for attempt in range(_POLL_RETRIES + 1):
            try:
                # Only status queries are retried. A configured POST here must be read-only.
                if query is None:
                    response = client.get(path, timeout=http_timeout())
                else:
                    response = client.post(path, json=query, timeout=http_timeout())
                if response.status_code not in (502, 503, 504):
                    break
                if attempt == _POLL_RETRIES:
                    response.raise_for_status()
                logger.warning("Video status query returned %d, retry %d/%d",
                               response.status_code, attempt + 1, _POLL_RETRIES)
            except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
                if attempt == _POLL_RETRIES:
                    raise
                logger.warning("Video status query failed (%s), retry %d/%d",
                               type(exc).__name__, attempt + 1, _POLL_RETRIES)
            wait_for_poll()
        data = response.raise_for_status().json()
        status = str(_field(data, params.status_field))
        if status in params.failure_statuses:
            raise ValueError(f"Video task {status}")
        if status == params.success_status:
            raw_url = str(_field(data, params.video_url_field))
            try:
                url = httpx.URL(raw_url)
            except httpx.InvalidURL:
                raise ValueError("Invalid video URL") from None
            if url.scheme not in ("http", "https") or not url.host or url.userinfo or "\\" in raw_url:
                raise ValueError("Invalid video URL")
            return elapsed() * 1000, raw_url
        wait_for_poll()


def _partial_video_result(latencies, urls, error):
    # A partial set is useful for diagnosis but cannot supply a completed run mean.
    return ModuleResult(error=error, video_urls=urls,
                        metrics={"e2e_ms": latencies} if latencies else {})


def _request_error(exc):
    # Never copy request URLs, authorization headers or a response body into
    # the worker log, error summary or progress events.
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, (httpx.HTTPError, httpx.InvalidURL, json.JSONDecodeError)):
        return type(exc).__name__
    return str(exc)


class PerfVideoModule(TestModule):
    name = "perf_video_t2v"
    measurement_sources = tuple(Path(__file__).with_name(name) for name in (
        "video_dataset.py", "video_template.py", "video_output.py", "point_metrics.py",
    ))
    display_name = "Text-to-Video"
    description = "Measure serial prompt latency, success rate and delivered video pixels per second."
    ParamsSchema = PerfVideoParams
    metric_namespace = "video"
    metric_definitions = (dict(
        id=_PIXEL_RATE, name="Output pixel throughput", type="float", unit="MPix/s",
        category="throughput", direction="higher", min=0,
        description="Million output pixels from all successful MP4s per generation wall second, "
                    "including failed attempts and excluding downloads and inspection.",
    ),)
    metrics_descriptors: ClassVar[list[MetricDescriptor]] = [
        MetricDescriptor("e2e_mean_ms", "Mean video latency", "ms", higher_is_better=False),
        MetricDescriptor("uptime", "Request success rate", "%"),
        MetricDescriptor("output_mpix_s", "Output pixel throughput", "MPix/s"),
    ]
    default_metric_configs: ClassVar[list[MetricConfig]] = [
        MetricConfig("e2e_mean_ms"), MetricConfig("uptime"), MetricConfig("output_mpix_s"),
    ]

    @staticmethod
    def metric_provider(params):
        from llm_metric_schema import ModuleMetrics

        return ModuleMetrics(capabilities=[
            {"id": "e2e_latency", "statistics": ["mean"]},
            {"id": "success_rate"},
            {"id": _PIXEL_RATE},
        ])

    @staticmethod
    def measurement_provider(params, result):
        raw = result.metrics
        if result.error:
            # Interrupted batches and setup errors provide no whole-batch result.
            if raw.get("attempted_requests") and raw.get("successful_requests") == 0:
                return single_point({}, [reading("success_rate", 0)], failure="all_requests_failed")
            return None
        return single_point({}, [
            reading("e2e_latency", raw["e2e_mean_ms"], stat="mean"),
            reading("success_rate", raw["uptime"]),
            reading(_PIXEL_RATE, raw["output_mpix_s"],
                    missing="insufficient_coverage" if raw["output_mpix_s"] is None else None),
        ])

    def run(self, endpoint, params, output_dir, progress_cb=_noop_progress, cancel_event=None):
        path = Path(__file__).resolve().parents[2] / params.dataset_path
        cancel = cancel_event or Event()
        latencies, urls = [], []
        attempted = 0
        first_error = None
        where = params.dataset_path
        try:
            samples = video_samples(
                path, params.mode,
                encoding=getattr(params, "image_encoding", "base64"),
                max_references=getattr(params, "max_reference_images", 16),
            )
            with _video_client(endpoint) as client:
                for sample in samples:
                    if cancel.is_set():
                        raise BenchmarkCancelled()
                    where = f"line {sample.line_no}"
                    body = request_body(params.request_template, params.mode, sample, endpoint.model)
                    payload = _encode_request(body)
                    if not attempted:
                        start = monotonic()
                    attempted += 1
                    try:
                        latency, url = _generate(client, payload, params, cancel)
                    except (_VideoConfigError, httpx.UnsupportedProtocol, httpx.LocalProtocolError):
                        raise
                    except (TimeoutError, ValueError, httpx.HTTPError) as exc:
                        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403, 405):
                            raise
                        message = f"Video {where}: {_request_error(exc)}"
                        first_error = first_error or message
                        logger.warning("%s", message)
                    else:
                        latencies.append(latency)
                        urls.append(url)
                        message = f"Video {attempted}: {latency / 1000:.2f} s"
                    wall_s = monotonic() - start
                    progress_cb(sample.progress, message)
                    where = params.dataset_path
            if cancel.is_set():
                raise BenchmarkCancelled()
            if not attempted:
                raise ValueError("Empty video dataset")
            metrics = dict(attempted_requests=attempted, successful_requests=len(urls),
                           error_requests=attempted - len(urls), uptime=len(urls) / attempted,
                           generation_wall_s=wall_s, e2e_ms=latencies)
            if not urls:
                return ModuleResult(metrics=metrics, error=f"All video requests failed. {first_error}")
            metrics["e2e_mean_ms"] = fmean(latencies)
            pixels = output_pixels(urls, cancel, endpoint.run_context.get("video_download_base_url"))
            if cancel.is_set():
                raise BenchmarkCancelled()
            metrics["output_mpix_s"] = pixels / 1_000_000 / wall_s if pixels is not None and wall_s > 0 else None
            return ModuleResult(metrics=metrics, video_urls=urls)
        except BenchmarkCancelled as exc:
            exc.partial_result = _partial_video_result(latencies, urls, "Canceled")
            raise
        except (OSError, EOFError, ValueError, zipfile.BadZipFile, NotImplementedError, zlib.error,
                httpx.HTTPError, httpx.InvalidURL) as exc:
            return _partial_video_result(latencies, urls, f"Video {where}: {_request_error(exc)}")


class FirstLastFrameVideoModule(PerfVideoModule):
    name = "perf_video_flf2v"
    display_name = "First & Last Frames to Video"
    description = "Measure latency, success rate and output pixel throughput for frame pairs from a ZIP."
    ParamsSchema = FirstLastFrameParams


class ReferenceVideoModule(PerfVideoModule):
    name = "perf_video_r2v"
    display_name = "Reference Images to Video"
    description = "Measure latency, success rate and output pixel throughput for reference images from a ZIP."
    ParamsSchema = ReferenceVideoParams
