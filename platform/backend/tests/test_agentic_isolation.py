"""Offline tests of Agentic submission identity, load and endpoint isolation."""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException

from app.core.execution import SnapshotError, submitted_modules
from bench.modules.agentic import AgenticModule, AgenticParams
from bench.modules.base import BenchmarkCancelled, EndpointConfig
from bench.tests import d_agentic as agentic
from test_execution_snapshot import make_bench, submit
from test_replay_measurement import seal


def dataset(path, count=1):
    path.mkdir()
    messages = [{"role": "user", "content": path.name}]
    (path / "test.json").write_text(json.dumps([{"messages": messages}] * count))
    return path


def test_default_is_bound_at_seal_and_cannot_drift(monkeypatch):
    bench = make_bench(("agentic", {"dataset_path": ""}))
    monkeypatch.delenv("AGENTIC_TEST_DATASET_PATH", raising=False)
    with pytest.raises(SnapshotError, match="dataset_path"):
        seal(bench)
    monkeypatch.setenv("AGENTIC_TEST_DATASET_PATH", "/datasets/version1")
    seal(bench)
    sub, runs = submit(monkeypatch, bench)
    monkeypatch.setenv("AGENTIC_TEST_DATASET_PATH", "/datasets/version2")
    assert (
        submitted_modules(sub, runs)[0].params_json["dataset_path"]
        == "/datasets/version1"
    )
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, bench)
    assert exc.value.status_code == 409


def test_shards_are_balanced_and_complete():
    samples = list(range(5))
    shards = agentic._split_samples(samples, 4)
    assert [len(s) for s in shards] == [2, 1, 1, 1]
    assert [x for shard in shards for x in shard] == samples


@pytest.mark.parametrize("kind", ["missing", "empty", "file", "underfilled"])
def test_invalid_source_is_rejected_before_traffic(tmp_path, monkeypatch, kind):
    default = dataset(tmp_path / "default", 2)
    monkeypatch.setenv("AGENTIC_TEST_DATASET_PATH", str(default))
    path = tmp_path / kind
    if kind == "file":
        path.write_text("one prompt")
    elif kind != "missing":
        dataset(path, count=1 if kind == "underfilled" else 0)
    started = []
    monkeypatch.setattr(agentic.Executor, "start", lambda self: started.append(True))
    result = AgenticModule().run(
        EndpointConfig("http://example.invalid", "model"),
        AgenticParams(dataset_path=str(path), concurrency=2, max_seconds=1),
        str(tmp_path / "out"),
    )
    assert not started
    assert result.error and not result.metrics
    if kind == "underfilled":
        assert "1" in result.error and "2" in result.error


def test_interleaved_runs_keep_target_and_workload_separate(tmp_path, monkeypatch):
    # Force both runs to enter the loader before either can issue its first query.
    barrier = threading.Barrier(2)
    parse = agentic.parse_testset
    received = []
    original = agentic._mq.MODEL_NAME, agentic._mq.API_KEY, agentic._mq.MESSAGES_URL
    monkeypatch.setenv("AGENTIC_TEST_DATASET_PATH", "/unused")

    def load(path):
        barrier.wait(timeout=5)
        return parse(path)

    class Response:
        text = ""

        def __init__(self, status):
            self.status_code = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def close(self):
            pass

        def iter_lines(self, **kwargs):
            time.sleep(0.05)
            yield b'data: {"choices":[{"delta":{"content":"a"}}]}'
            yield b'data: {"choices":[{"delta":{"content":"b"}}]}'

    def post(url, payload, headers):
        received.append(
            (
                url,
                payload["model"],
                payload["messages"][0]["content"],
                headers["Authorization"],
                headers["x-api-key"],
            )
        )
        return Response(404 if url.endswith("/messages") else 200)

    monkeypatch.setattr(agentic, "parse_testset", load)
    monkeypatch.setattr(agentic._mq, "post_stream", post)

    def run(name):
        return AgenticModule().run(
            EndpointConfig(f"http://{name}.invalid/v1", name, f"test-{name}"),
            AgenticParams(
                dataset_path=str(dataset(tmp_path / name)), concurrency=1, max_seconds=1
            ),
            str(tmp_path / f"out-{name}"),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(run, ["alpha", "beta"]))
    assert all(r.error is None for r in results)
    assert set(received) == {
        (
            f"http://{name}.invalid/v1/{route}",
            name,
            name,
            f"Bearer test-{name}",
            f"test-{name}",
        )
        for name in ["alpha", "beta"]
        for route in ["messages", "chat/completions"]
    }
    assert original == (
        agentic._mq.MODEL_NAME,
        agentic._mq.API_KEY,
        agentic._mq.MESSAGES_URL,
    )
    for result in results:
        assert result.metrics["window_evidence"]["requests_by_user"][0] > 0
        assert "test-alpha" not in repr(result) and "test-beta" not in repr(result)


def test_cancel_stops_users_and_prevents_followup_requests(tmp_path, monkeypatch):
    cancel = threading.Event()
    requests = []

    def generate(*args, **kwargs):
        requests.append(threading.current_thread())
        cancel.set()
        yield "one"

    monkeypatch.setattr(agentic._mq, "query_model", generate)
    with pytest.raises(BenchmarkCancelled):
        AgenticModule().run(
            EndpointConfig("http://mock.invalid", "model"),
            AgenticParams(
                dataset_path=str(dataset(tmp_path / "input")),
                concurrency=1,
                max_seconds=1,
            ),
            str(tmp_path / "out"),
            cancel_event=cancel,
        )
    assert len(requests) == 1 and not requests[0].is_alive()


def test_completion_time_is_recorded_before_consumer_drains_the_queue():
    t = agentic.Executor(
        "T-000", threading.Event(), {}, None, query=lambda *args: iter(["a", "b"])
    )
    record = t._exec_query("sample", 1)
    deadline = time.monotonic()
    assert record["completed_at"] <= deadline
    # A slow consumer handling an already completed query must count its success.
    raw = agentic._compute_metrics(
        [record, {**record, "completed_at": deadline + 1}], deadline
    )
    assert raw["total_queries"] == raw["incomplete_queries"] == 1
