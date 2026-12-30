"""End-to-end probe aggregation with deterministic, offline response streams."""

import json
from unittest.mock import MagicMock

import pytest

from bench.modules import get_module
from bench.modules.base import EndpointConfig
from bench.tests.functional import fixed_request_probe as probe


TARGET = dict(api_url="http://target.invalid/v1", model="model", api_key="fake")
REQUEST = {"messages": [{"role": "user", "content": "test"}]}
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "lookup",
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
                "required": ["query"],
                "additionalProperties": False,
            },
        },
    },
    {"function": {"name": "ping"}},
]


@pytest.mark.parametrize(
    "text",
    [
        '{"hallucination":"unknown"}',
        '{"hallucination":null}',
        '{"hallucination":2}',
        '{"hallucination":-1}',
        '{"hallucination":1.5}',
        '{"hallucination":0.5}',
        '{"hallucination":false,"hallucination":true}',
        "hallucination: yesterday",
        "hallucination: 10",
        "hallucination: falseish",
        "{}",
        "no verdict",
        '{"hallucination":false} {"hallucination":true}',
        '{"hallucination":true',
    ],
)
def test_unknown_is_not_a_favorable_judgment(text):
    assert probe._parse_judge_verdict(text) is None


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('{"hallucination": true}', True),
        ('{"hallucination": false}', False),
        ('```json\n{"hallucination": "no"}\n```', False),
        ("hallucination: yes", True),
    ],
)
def test_unambiguous_verdict(text, expected):
    assert probe._parse_judge_verdict(text) is expected


def test_judge_provenance_and_usage_are_separate_from_target(monkeypatch):
    judgments = iter(
        [
            probe.ChatOutcome(
                ok=True,
                content='{"hallucination":"unknown"}',
                reasoning='{"hallucination":false}',
            ),
            probe.ChatOutcome(
                ok=True, reasoning='{"hallucination":true}', completion_tokens=91
            ),
            probe.ChatOutcome(ok=False),
            probe.ChatOutcome(
                ok=True, content='{"hallucination":false}', completion_tokens=90
            ),
        ]
    )

    def reply(session, url, payload, timeout):
        if payload["messages"][0]["content"] == "test":
            return probe.ChatOutcome(ok=True, content="reply", completion_tokens=0)
        return next(judgments)

    monkeypatch.setattr(probe, "send_chat", reply)
    raw = probe.HallucinationProbe(
        **TARGET,
        request=REQUEST,
        num_requests=4,
        judge_concurrency=1,
        summarize_context=False,
    ).run()
    assert raw["judged_requests"] == raw["judge_error_count"] == 2
    assert raw["hallucination_rate"] == 0.5
    assert raw["judge_call_errors"] == raw["judge_parse_errors"] == 1
    assert raw["judge_reasoning_verdicts"] == 1
    assert raw["self_judge_requests"] == 4
    assert raw["avg_completion_tokens"] == 0
    assert raw["completion_tokens_reported_requests"] == 4
    assert "fake" not in repr(raw)


def tool_run(monkeypatch, calls, tools=TOOLS):
    monkeypatch.setattr(
        probe, "send_chat", lambda *args: probe.ChatOutcome(ok=True, tool_calls=calls)
    )
    return probe.ToolCallProbe(
        **TARGET, request={**REQUEST, "tools": tools}, num_requests=1
    ).run()


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("unknown", "{}"),
        ("lookup", ""),
        ("lookup", "42"),
        ("lookup", "[]"),
        ("lookup", "null"),
        ("lookup", "true"),
        ("lookup", "{}"),
        ("lookup", '{"query":42}'),
        ("lookup", '{"query":"a","other":1}'),
        ("lookup", '{"query":"a","query":"b"}'),
        ("ping", '{"x":NaN}'),
    ],
)
def test_one_bad_call_invalidates_the_response(monkeypatch, name, arguments):
    raw = tool_run(
        monkeypatch,
        [
            dict(name="lookup", arguments='{"query":"ok"}'),
            dict(name=name, arguments=arguments),
        ],
    )
    assert raw["invalid_tool_call_count"] == 1 and raw["tool_call_success_rate"] == 0


def test_all_calls_must_match_their_own_declarations(monkeypatch):
    raw = tool_run(
        monkeypatch,
        [
            dict(name="lookup", arguments='{"query":"ok"}'),
            dict(name="ping", arguments="{}"),
        ],
    )
    assert raw["valid_tool_call_count"] == raw["tool_call_success_rate"] == 1


@pytest.mark.parametrize(
    "tools",
    [
        [],
        [TOOLS[0], TOOLS[0]],
        [{"function": {"name": "f", "parameters": {"type": "bogus"}}}],
        [
            {
                "function": {
                    "name": "f",
                    "parameters": {"$ref": "https://example.invalid/schema"},
                }
            }
        ],
    ],
)
def test_invalid_tool_manifest_is_rejected_before_sending(monkeypatch, tools):
    monkeypatch.setattr(
        probe, "send_chat", lambda *args: pytest.fail("unexpected traffic")
    )
    with pytest.raises(ValueError, match="tool|schema"):
        probe.ToolCallProbe(
            **TARGET, request={**REQUEST, "tools": tools}, num_requests=1
        ).run()


@pytest.mark.parametrize(
    ("values", "mean", "count"),
    [
        ([0, 0], 0, 2),
        ([0, 4], 2, 2),
        ([None, 4], None, 1),
        ([None, None], None, 0),
    ],
)
def test_partial_usage_is_not_a_zero_or_a_representative_mean(
    monkeypatch, values, mean, count
):
    outcomes = iter(probe.ChatOutcome(ok=True, completion_tokens=n) for n in values)
    monkeypatch.setattr(probe, "send_chat", lambda *args: next(outcomes))
    raw = probe.ToolCallProbe(
        **TARGET, request={**REQUEST, "tools": TOOLS}, num_requests=2, concurrency=1
    ).run()
    assert raw["avg_completion_tokens"] == mean
    assert raw["completion_tokens_reported_requests"] == count


@pytest.mark.parametrize(
    ("value", "expected"), [(None, None), (0, 0), (-1, None), (True, None), (4, 4)]
)
def test_final_usage_distinguishes_zero_from_absent(value, expected):
    session = MagicMock()
    response = session.post.return_value.__enter__.return_value
    response.iter_content.return_value = [
        b'data: {"usage":{"completion_tokens":1}}\n',
        (
            "data: " + json.dumps({"usage": {"completion_tokens": value}}) + "\n"
        ).encode(),
    ]
    outcome = probe.send_chat(session, "http://mock.invalid", {}, 1)
    assert outcome.ok and outcome.completion_tokens == expected


@pytest.mark.parametrize("name", ["hallucination", "tool_call_success"])
def test_explicit_capture_is_not_replaced(tmp_path, monkeypatch, name):
    monkeypatch.setattr(
        probe, "send_chat", lambda *args: pytest.fail("unexpected traffic")
    )
    cls = get_module(name)
    result = cls().run(
        EndpointConfig(**TARGET),
        cls.ParamsSchema(dataset_path=str(tmp_path / "missing.json"), num_requests=1),
        str(tmp_path),
    )
    assert result.error and "missing.json" in result.error


def test_json_schema_references_stay_local(monkeypatch):
    local = {
        "$defs": {"query": {"type": "string"}},
        "type": "object",
        "properties": {"query": {"$ref": "#/$defs/query"}},
    }
    tools = [{"function": {"name": "lookup", "parameters": local}}]
    assert (
        tool_run(monkeypatch, [dict(name="lookup", arguments='{"query":"ok"}')], tools)[
            "valid_tool_call_count"
        ]
        == 1
    )
    assert (
        tool_run(monkeypatch, [dict(name="lookup", arguments='{"query":42}')], tools)[
            "invalid_tool_call_count"
        ]
        == 1
    )


def test_sdk_style_multiple_calls_without_indices_are_separate():
    session = MagicMock()
    response = session.post.return_value.__enter__.return_value
    calls = [
        {"function": {"name": "ping", "arguments": "{}"}},
        {"function": {"name": "lookup", "arguments": '{"query":"q"}'}},
    ]
    response.iter_content.return_value = [
        json.dumps({"choices": [{"message": {"tool_calls": calls}}]}).encode()
    ]
    outcome = probe.send_chat(session, "http://mock.invalid", {}, 1)
    assert outcome.ok and outcome.tool_calls == [c["function"] for c in calls]


def test_measurement_only_keeps_unjudged_evidence_without_a_verdict(
    monkeypatch, tmp_path
):
    from test_scan_measurements import exercise

    path = tmp_path / "sample.json"
    path.write_text(json.dumps(REQUEST))
    monkeypatch.setattr(probe, "send_chat", lambda *a: probe.ChatOutcome(ok=True))
    doc = exercise(
        monkeypatch,
        tmp_path,
        "hallucination",
        dict(dataset_path=str(path), num_requests=2, summarize_context=False),
        only=True,
    )
    (run,) = doc["runs"]
    assert run["status"] == "done" and run["score"] is run["passed"] is None
    rows = run["measurement"]["points"][0]["readings"]
    rate = next(row for row in rows if row["id"] == "hallucination.hallucination_rate")
    assert rate["value"] is None and rate["reason"] == "no_samples"
    assert run["metrics_json"]["non_hallucination_rate"] is None


@pytest.mark.parametrize(
    "text",
    [
        '[{"hallucination":false}]',
        '{"hallucination":false} hallucination: true',
        'hallucination: true\n```json\n{"hallucination":false}\n```',
    ],
)
def test_prose_or_arrays_cannot_supply_a_competing_verdict(text):
    assert probe._parse_judge_verdict(text) is None


def test_nonfinite_numeric_tool_argument(monkeypatch):
    tools = [{"function": {"name": "count", "parameters": {"type": "object"}}}]
    raw = tool_run(monkeypatch, [dict(name="count", arguments='{"n": 1e9999}')], tools)
    assert raw["invalid_tool_call_count"] == 1


def test_tool_validator_dependency_is_required_before_traffic(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "jsonschema", None)
    monkeypatch.setattr(probe, "send_chat", lambda *a: pytest.fail("unexpected traffic"))
    with pytest.raises(ValueError, match="locked backend dependencies"):
        probe.ToolCallProbe(
            **TARGET, request={**REQUEST, "tools": TOOLS}, num_requests=1
        ).run()


def chat_response(chunks):
    session = MagicMock()
    response = session.post.return_value.__enter__.return_value
    response.iter_content.return_value = chunks
    return probe.send_chat(session, "http://mock.invalid", {}, 1)


@pytest.mark.parametrize("stream", [False, True])
def test_response_framing_keeps_final_usage_and_content(stream):
    body = {
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"completion_tokens": 2},
    }
    if stream:
        payload = b"data: " + json.dumps(body).encode()
    else:
        payload = json.dumps(body, indent=2).encode() + b"\n"
    result = chat_response([payload[:1], payload[1:5], payload[5:]])
    assert result.ok and result.content == "ok" and result.completion_tokens == 2


@pytest.mark.parametrize(
    "payload",
    [b"", b"data: [DONE]\n", b'data: {"error": {"code": 500}}', b'data: {"choices":'],
)
def test_error_or_malformed_chat_is_a_request_error(payload):
    result = chat_response([payload])
    assert not result.ok and result.completion_tokens is None


def test_truncated_stream_cannot_supply_evidence(monkeypatch):
    monkeypatch.setattr(probe, "PROBE_MAX_SSE_EVENTS", 1)
    result = chat_response([b'data: {"usage":{"completion_tokens":1}}\ndata: {}\n'])
    assert not result.ok and result.completion_tokens is None
