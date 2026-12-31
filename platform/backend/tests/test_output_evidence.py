"""Native and structured long-output reports must not infer token counts from chunks."""

import json
import threading
from unittest.mock import MagicMock

import pytest

from bench.modules import get_module
from bench.modules.base import EndpointConfig
from bench.tests.functional import long_output


def run(monkeypatch, tmp_path, frames, *, cancel=None, failure=None, count=1):
    session = MagicMock()
    response = session.return_value.__enter__.return_value.post.return_value.__enter__.return_value
    monkeypatch.setattr(long_output.requests, "Session", session)
    if failure:
        response.raise_for_status.side_effect = failure
    response.iter_lines.side_effect = (
        frames
        if callable(frames)
        else lambda: iter("data: " + json.dumps(item) for item in frames)
    )
    cls = get_module("case_truncation")
    p = cls.ParamsSchema(concurrency=count, output_tokens=2, completion_ratio=1)
    result = cls().run(
        EndpointConfig("http://mock.invalid/v1", "model"),
        p,
        str(tmp_path),
        cancel_event=cancel,
    )
    m = cls.measurement_provider(p, result)
    return result.metrics, m.points[0]


@pytest.mark.parametrize("reported", [None, 0, 1, 2])
def test_only_the_final_usage_can_meet_the_target(monkeypatch, tmp_path, reported):
    finish = {"choices": [{"finish_reason": "length"}]}
    if reported is not None:
        finish["usage"] = {"completion_tokens": reported}
    raw, point = run(
        monkeypatch,
        tmp_path,
        [
            {
                "choices": [{"delta": {"content": "two words"}}],
                "usage": {"completion_tokens": 4},
            },
            {"choices": [{"delta": {"content": "more words"}}]},
            finish,
        ],
    )
    assert raw["completion_ratio"] == (1 if reported == 2 else 0)
    assert raw["avg_output_tokens"] == reported
    evidence = raw["length_evidence"]
    assert evidence["token_histogram"] == (
        {} if reported is None else {str(reported): 1}
    )
    rate = next(r for r in point.readings if r.id == "case_truncation.target_met_rate")
    if reported is None:
        assert rate.reason == "insufficient_coverage" and rate.value is None
        assert evidence["issues"] == {"missing_final_usage": 1}
    else:
        assert rate.value == raw["completion_ratio"]
        assert not evidence["issues"]


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (long_output.requests.Timeout("not a credential"), "timeout"),
        (long_output.requests.ConnectionError("disconnected"), "transport"),
        (long_output.requests.HTTPError("HTTP error"), "http"),
    ],
)
def test_request_issues_are_classified_without_recording_error_text(
    monkeypatch, tmp_path, error, kind
):
    raw, point = run(monkeypatch, tmp_path, [], failure=error)
    assert raw["length_evidence"]["issues"] == {kind: 1}
    assert str(error) not in repr(raw)
    assert (
        next(r for r in point.readings if r.id == "case_truncation.error_rate").value
        == 1
    )


def test_cancelled_streams_do_not_become_successful_samples(monkeypatch, tmp_path):
    cancel = threading.Event()
    started = threading.Barrier(3)
    workers = []

    def stream():
        workers.append(threading.current_thread())
        started.wait(timeout=5)
        cancel.set()
        yield 'data: {"choices":[{"finish_reason":"length"}],"usage":{"completion_tokens":2}}'

    raw, point = run(monkeypatch, tmp_path, stream, count=3, cancel=cancel)
    assert len(workers) == 3 and not any(t.is_alive() for t in workers)
    assert raw["length_evidence"]["issues"] == {"canceled": 3}
    assert point.status == "failed" and point.reason == "interrupted"
