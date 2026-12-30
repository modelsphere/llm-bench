"""Measure async text-to-video requests serially, stopping at the first result URL."""

import json
import logging
from pathlib import Path
from statistics import fmean
from threading import Event
from time import monotonic
from typing import ClassVar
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
from bench.replay_test.jsonl_io import count_lines, open_text

logger = logging.getLogger(__name__)
_POLL_RETRIES = 2


def _video_client(endpoint):
    headers = {"Authorization": f"Bearer {endpoint.api_key}"} if endpoint.api_key else {}
    # A poll can land exactly as the server expires an idle connection.
    return httpx.Client(base_url=endpoint.api_url, headers=headers, limits=httpx.Limits(max_keepalive_connections=0))


class PerfVideoParams(BaseModel, str_min_length=1, str_strip_whitespace=True, allow_inf_nan=False):
    dataset_path: str = Field("bench/examples/video.jsonl", pattern=r"\.jsonl(\.gz)?$",
                              description='One JSON object per line: {"prompt": "a text description"}')
    submit_path: str = Field("/videos", pattern=r"^/[^/]", description="POST path relative to the endpoint.")
    status_path: str = Field("/videos/{id}", pattern=r"^/[^/{}][^{}]*\{id\}[^{}]*$",
                             description="GET path relative to the endpoint. {id} is the task ID.")
    prompt_field: str = Field("prompt", description="Request field for the prompt, e.g. input.text")
    task_id_field: str = "id"
    status_field: str = "status"
    success_status: str = "completed"
    failure_statuses: list[str] = ["failed", "canceled", "cancelled"]
    video_url_field: str = Field("url", description="Dot path, e.g. data.outputs.0.url")
    poll_interval: float = Field(2, gt=0, description="Seconds between status checks.")
    request_timeout: float = Field(600, gt=0, description="Total seconds per video, including polling.")

    @model_validator(mode="after")
    def validate_mapping(self):
        keys = self.prompt_field.split(".")
        if keys[0] == "model" or not all(keys):
            raise ValueError("Prompt path must not overwrite model or contain empty keys")
        if self.success_status in self.failure_statuses:
            raise ValueError("Success and failure statuses must be distinct")
        return self


def _body(line, model, prompt_field):
    row = json.loads(line)
    if not isinstance(row, dict) or row.keys() != {"prompt"}:
        raise ValueError("Expected a text-to-video object with only a prompt field")
    value = row["prompt"]
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected a non-empty text prompt")
    for key in reversed(prompt_field.split(".")):
        value = {key: value}
    return {**value, "model": model}


def _field(data, path):
    try:
        for key in path.split("."):
            data = data[int(key)] if isinstance(data, list) else data[key]
    except (KeyError, IndexError, TypeError, ValueError):
        raise ValueError(f"Missing response field: {path}") from None
    if type(data) not in (str, int) or not str(data).strip():
        raise ValueError(f"Invalid response field: {path}")
    return str(data)


def _generate(client, body, params, cancel):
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
    response = client.post(params.submit_path, json=body, timeout=http_timeout())
    task_id = _field(response.raise_for_status().json(), params.task_id_field)
    path = params.status_path.replace("{id}", quote(task_id, safe=""))
    while True:
        for attempt in range(_POLL_RETRIES + 1):
            try:
                response = client.get(path, timeout=http_timeout())
                if response.status_code not in (502, 503, 504):
                    break
                if attempt == _POLL_RETRIES:
                    response.raise_for_status()
                logger.warning("Video status GET returned %d, retry %d/%d",
                               response.status_code, attempt + 1, _POLL_RETRIES)
            except (httpx.NetworkError, httpx.TimeoutException, httpx.RemoteProtocolError) as exc:
                if attempt == _POLL_RETRIES:
                    raise
                logger.warning("Video status GET failed (%s), retry %d/%d",
                               type(exc).__name__, attempt + 1, _POLL_RETRIES)
            wait_for_poll()
        data = response.raise_for_status().json()
        status = _field(data, params.status_field)
        if status in params.failure_statuses:
            raise ValueError(f"Video task {status}")
        if status == params.success_status:
            raw_url = _field(data, params.video_url_field)
            url = httpx.URL(raw_url)
            if url.scheme not in ("http", "https") or not url.host or url.userinfo or "\\" in raw_url:
                raise ValueError("Invalid video URL")
            return elapsed() * 1000, raw_url
        wait_for_poll()


def _partial_video_result(latencies, urls, error):
    # A partial set is useful for diagnosis but cannot supply a completed run mean.
    return ModuleResult(error=error, video_urls=urls,
                        metrics={"e2e_ms": latencies} if latencies else {})


class PerfVideoModule(TestModule):
    name = "perf_video"
    display_name = "Text-to-Video Latency"
    description = "Submit JSONL prompts sequentially and time each until a video URL is returned."
    ParamsSchema = PerfVideoParams
    metrics_descriptors: ClassVar[list[MetricDescriptor]] = [
        MetricDescriptor("e2e_mean_ms", "Mean video latency", "ms", higher_is_better=False)
    ]
    default_metric_configs: ClassVar[list[MetricConfig]] = [MetricConfig("e2e_mean_ms")]

    @staticmethod
    def metric_provider(params):
        from llm_metric_schema import ModuleMetrics

        return ModuleMetrics(capabilities=[{"id": "e2e_latency", "statistics": ["mean"]}])

    @staticmethod
    def measurement_provider(params, result):
        if not result.error:
            return single_point({}, [reading("e2e_latency", result.metrics["e2e_mean_ms"], stat="mean")])

    @staticmethod
    def request_body(line, model, params):
        return _body(line, model, params.prompt_field)

    def run(self, endpoint, params, output_dir, progress_cb=_noop_progress, cancel_event=None):
        path = Path(__file__).resolve().parents[2] / params.dataset_path
        cancel = cancel_event or Event()
        latencies = []
        urls = []
        line_no = 0
        try:
            total = count_lines(path)
            if not total:
                return ModuleResult(error="Empty video dataset")
            with open_text(path) as rows, _video_client(endpoint) as client:
                for line_no, line in enumerate(rows, 1):
                    if not line.strip():
                        continue
                    body = self.request_body(line, endpoint.model, params)
                    latency, url = _generate(client, body, params, cancel)
                    latencies.append(latency)
                    urls.append(url)
                    progress_cb(len(latencies) / total, f"Video {len(latencies)}/{total}: {latency / 1000:.2f} s")
        except BenchmarkCancelled as exc:
            exc.partial_result = _partial_video_result(latencies, urls, "Canceled")
            raise
        except (OSError, ValueError, httpx.HTTPError, httpx.InvalidURL) as exc:
            where = f"line {line_no}" if line_no else params.dataset_path
            return _partial_video_result(latencies, urls, f"Video JSONL {where}: {exc}")
        return ModuleResult(metrics={"e2e_mean_ms": fmean(latencies), "e2e_ms": latencies}, video_urls=urls)
