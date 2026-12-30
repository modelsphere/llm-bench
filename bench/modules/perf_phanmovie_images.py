"""Image-conditioned Phanmovie V3 measurements with ZIP-backed datasets."""

import json
import zipfile
import zlib
from pathlib import Path
from statistics import fmean
from threading import Event
from typing import ClassVar

import httpx
from pydantic import Field

from bench.modules.base import BenchmarkCancelled, ModuleResult, _noop_progress
from bench.modules.perf_phanmovie import PhanmovieParams
from bench.modules.perf_video import PerfVideoModule, _generate, _partial_video_result, _video_client
from bench.modules.video_dataset import (
    MAX_REQUEST_BYTES,
    Mode,
    VideoSample,
    video_samples,
)


class FramesParams(PhanmovieParams):
    dataset_path: str = Field(
        "/app/dataset/video/first-last-v1.zip", pattern=r"\.zip$",
        description="Shared ZIP with dataset.jsonl, first_frame and last_frame images, and optional prompts.",
    )


class MsrParams(PhanmovieParams):
    dataset_path: str = Field(
        "/app/dataset/video/msr-v1.zip", pattern=r"\.zip$",
        description="Shared ZIP with dataset.jsonl, prompts, reference_images and/or background_image.",
    )


class PhanmovieFramesModule(PerfVideoModule):
    name = "perf_phanmovie_frames"
    display_name = "Phanmovie V3 · First & Last Frames"
    description = "Measure time from submitting a pair of frames to receiving the video URL."
    ParamsSchema = FramesParams
    mode: ClassVar[Mode] = "frames"
    measurement_sources = tuple(Path(__file__).with_name(name) for name in (
        "video_dataset.py", "perf_phanmovie.py",
    ))

    @staticmethod
    def request_body(sample: VideoSample, model, params):
        content = []
        if sample.prompt:
            content.append({"type": "text", "text": sample.prompt})
        for role, data in sample.images:
            content.append({"type": "image_url", "role": role, "image_url": {"url": data}})
        body = {"model": model, "content": content}
        if all(role == "reference_image" for role, _ in sample.images):
            # Subjects are explicit. Do not let V3 reclassify a subject as the background.
            body["background_image"] = "skipped"
        size = len(json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode())
        if size > MAX_REQUEST_BYTES:
            raise ValueError("encoded V3 request exceeds 32 MiB")
        return body

    def run(self, endpoint, params, output_dir, progress_cb=_noop_progress, cancel_event=None):
        if endpoint.model != "phan-m1":
            return ModuleResult(error="Phanmovie V3 requires model phan-m1")
        path = Path(__file__).resolve().parents[2] / params.dataset_path
        cancel = cancel_event or Event()
        latencies, urls = [], []
        where = params.dataset_path
        try:
            with _video_client(endpoint) as client:
                for sample in video_samples(path, self.mode):
                    if cancel.is_set():
                        raise BenchmarkCancelled()
                    where = f"dataset.jsonl line {sample.line_no}"
                    body = self.request_body(sample, endpoint.model, params)
                    latency, url = _generate(client, body, params, cancel)
                    latencies.append(latency)
                    urls.append(url)
                    progress_cb(sample.progress, f"Video {len(urls)}: {latency / 1000:.2f} s")
                    where = params.dataset_path
        except BenchmarkCancelled as exc:
            exc.partial_result = _partial_video_result(latencies, urls, "Canceled")
            raise
        except (OSError, EOFError, ValueError, zipfile.BadZipFile, NotImplementedError, zlib.error,
                httpx.HTTPError, httpx.InvalidURL) as exc:
            return _partial_video_result(latencies, urls, f"Video ZIP {where}: {exc}")
        return ModuleResult(metrics={"e2e_mean_ms": fmean(latencies), "e2e_ms": latencies}, video_urls=urls)


class PhanmovieMsrModule(PhanmovieFramesModule):
    name = "perf_phanmovie_msr"
    display_name = "Phanmovie V3 · MSR"
    description = "Measure time from submitting subject and/or background references to the video URL."
    ParamsSchema = MsrParams
    mode = "msr"
