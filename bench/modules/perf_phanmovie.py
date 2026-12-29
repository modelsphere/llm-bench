"""Text-to-video latency through the Phanmovie V3 API backed by the Executor."""

from typing import ClassVar

from pydantic import Field

from bench.modules.base import ModuleResult, _noop_progress
from bench.modules.perf_video import PerfVideoModule, PerfVideoParams, _body

TASKS = "/api/v3/contents/generations/tasks"


class PhanmovieParams(PerfVideoParams):
    submit_path: str = Field(TASKS, pattern=r"^/[^/]")
    status_path: str = Field(TASKS + "/{id}", pattern=r"^/[^/{}][^{}]*\{id\}[^{}]*$")
    # V3 requires a typed content array. A dotted prompt field cannot express it.
    prompt_field: ClassVar[str] = "prompt"
    task_id_field: str = "task_id"
    success_status: str = "succeeded"
    failure_statuses: list[str] = Field(default=["failed"])
    video_url_field: str = "content.video_url"


class PhanmovieModule(PerfVideoModule):
    name = "perf_phanmovie"
    display_name = "Phanmovie V3 · Text-to-Video"
    description = "Measure phan-m1 from V3 submission through prompt rewriting and GPU execution to the video URL."
    ParamsSchema = PhanmovieParams

    @staticmethod
    def request_body(line, model, params):
        prompt = _body(line, model, "prompt")["prompt"]
        return {"model": model, "content": [{"type": "text", "text": prompt}]}

    def run(self, endpoint, params, output_dir, progress_cb=_noop_progress, cancel_event=None):
        if endpoint.model != "phan-m1":
            return ModuleResult(error="Phanmovie V3 requires model phan-m1")
        return super().run(endpoint, params, output_dir, progress_cb, cancel_event)
