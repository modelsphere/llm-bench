"""Contract checks using actual aggregators with offline endpoints and synthetic input."""

import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from llm_metric_schema import MetricCatalog, MetricRef, ModuleMeasurement

from app.core.execution import SnapshotError, submitted_modules
from bench.modules import MODULE_REGISTRY, get_module
from bench.modules.base import ModuleResult
from bench.modules.catalog import build_catalog
from bench.tests import d_agentic
from bench.tests.functional import fixed_request_probe as probe
from bench.tests.functional import long_output
from bench.tests.functional.functional_acceptance import (
    TEST_CATALOG,
    FunctionalAcceptanceTest,
)
from test_execution_snapshot import make_bench, submit
from test_replay_measurement import reading, seal
from test_scan_measurements import exercise

AGENTIC = {"dataset_path": "sample", "concurrency": 2}
LONG = {"concurrency": 1, "output_tokens": 100, "completion_ratio": 0.9}
MODULES = [
    "agentic",
    "case_truncation",
    "hallucination",
    "tool_call_success",
    "functional_acceptance",
]


def test_all_modules_have_catalog_and_producer():
    configs = [(n, AGENTIC if n == "agentic" else c.default_params()) for n, c in MODULE_REGISTRY.items()]
    bench = seal(make_bench(*configs))
    catalog = MetricCatalog.model_validate(bench.metric_catalog_json["catalog"])
    assert all(i.capabilities for i in catalog.instances)
    assert bench.metric_catalog_json["measurement_versions"] == [1] * len(configs)
    for name, cls in MODULE_REGISTRY.items():
        assert cls.descriptor()["capabilities"], name


@pytest.mark.parametrize("module", MODULES)
def test_fixed_frozen_producers(monkeypatch, module):
    cls = get_module(module)
    bench = seal(make_bench((module, AGENTIC if module == "agentic" else cls.default_params())))
    sub, runs = submit(monkeypatch, bench)
    assert submitted_modules(sub, runs)[0].measurement_binding
    monkeypatch.setattr(cls, "measurement_sources", cls.measurement_sources[:-1])
    with pytest.raises(SnapshotError, match="measurement implementation"):
        submitted_modules(sub, runs)


def produce(module, config, raw):
    cls = get_module(module)
    params = cls.ParamsSchema(**config)
    result = ModuleResult(metrics=raw)
    m = cls.measurement_provider(params, result)
    catalog = build_catalog(make_bench((module, config)).modules)
    m.validate_for(catalog, module)
    return m


def agentic_window(records, active=2):
    evidence = {"nonempty_shards": active}
    raw = d_agentic._compute_metrics(records, deadline=4, evidence=evidence)
    return dict(**raw, window_evidence=evidence, reported_concurrency=2)


def sample_records():
    good = dict(completed_at=1, success=True, ts_token=[1.0, 2.0], tokens=["中文", "text"])
    return [
        good,
        {**good, "completed_at": 5},
        dict(completed_at=1, success=False, err_msg="HTTP"),
        dict(completed_at=1, success=False, err_msg="response without valid token"),
    ]


def test_character_rate_and_denominator():
    m = produce("agentic", AGENTIC, agentic_window(sample_records()))
    assert reading(m, "agentic.total_queries").value == 2
    assert reading(m, "agentic.incomplete_queries").value == 2
    assert reading(m, "agentic.errored_queries").value == 1
    assert reading(m, "agentic.uptime").value == 0.5
    assert reading(m, "agentic.output_character_rate", "mean").value == 6
    assert reading(m, "agentic.time_to_first_text", "p99").value == 1000
    assert reading(m, "agentic.text_interval", "p50").value == 1000
    assert not any(
        r.id in ("success_rate", "ttft", "output_token_rate")
        for r in m.points[0].readings
    )


def test_window_with_no_completed_requests():
    m = produce("agentic", AGENTIC, agentic_window([sample_records()[3]]))
    assert reading(m, "agentic.uptime").reason == "no_samples"
    assert reading(m, "agentic.incomplete_queries").value == 1
    assert reading(m, "agentic.time_to_first_text", "mean").reason == "no_samples"
    m = produce("agentic", AGENTIC, agentic_window([sample_records()[2]]))
    assert reading(m, "agentic.uptime").value == 0
    assert reading(m, "agentic.output_character_rate", "mean").reason == "no_samples"


@pytest.mark.parametrize("times", [[0.0], [0.0, 0.0]])
def test_real_zero_interval_is_not_no_sample(times):
    raw = agentic_window(
        [dict(completed_at=1, success=True, ts_token=times, tokens=["x"] * len(times))]
    )
    m = produce("agentic", AGENTIC, raw)
    assert reading(m, "agentic.time_to_first_text", "mean").value == 0
    assert reading(m, "agentic.output_character_rate", "mean").reason == "no_samples"
    interval = reading(m, "agentic.text_interval", "mean")
    if len(times) == 2:
        assert interval.value == 0
    else:
        assert interval.reason == "no_samples"


def _run_long(monkeypatch, tmp_path, frames):
    session = MagicMock()
    resp = session.return_value.__enter__.return_value.post.return_value.__enter__.return_value
    monkeypatch.setattr(long_output.requests, "Session", session)
    resp.iter_lines.return_value = ["data: " + json.dumps(f) for f in frames]
    if not frames:
        resp.raise_for_status.side_effect = long_output.requests.ConnectionError(
            "offline"
        )
    return (
        long_output.LongOutputTest("http://test", "mock", "", str(tmp_path), **LONG)
        .run()
        .metrics
    )


@pytest.mark.parametrize(
    "tokens,finish,expected",
    [(100, "length", 1), (90, "stop", 1), (89, "stop", 0), (0, "length", 0)],
)
def test_length_and_real_zero(monkeypatch, tmp_path, tokens, finish, expected):
    raw = _run_long(
        monkeypatch,
        tmp_path,
        [
            {
                "choices": [{"finish_reason": finish}],
                "usage": {"completion_tokens": tokens},
            }
        ],
    )
    m = produce("case_truncation", LONG, raw)
    assert reading(m, "case_truncation.target_met_rate").value == expected
    assert reading(m, "case_truncation.short_output_rate").value == 1 - expected
    assert reading(m, "case_truncation.output_tokens", "mean").value == tokens


@pytest.mark.parametrize(
    "frames",
    [
        [
            {
                "choices": [
                    {"finish_reason": "length", "delta": {"content": "many tokens"}}
                ]
            }
        ],
        [
            {"usage": {"completion_tokens": 90}},
            {"choices": [{"delta": {"content": "tail"}, "finish_reason": "stop"}]},
        ],
        [{"usage": {"completion_tokens": 100}}],
        [
            {"usage": {"completion_tokens": 100}},
            {"choices": [{"finish_reason": "stop", "delta": {}}]},
        ],
    ],
)
def test_proxies_and_partial_usage_cannot_pass(monkeypatch, tmp_path, frames):
    raw = _run_long(monkeypatch, tmp_path, frames)
    m = produce("case_truncation", LONG, raw)
    assert (
        reading(m, "case_truncation.target_met_rate").reason == "insufficient_coverage"
    )
    assert reading(m, "case_truncation.output_tokens", "mean").value is None
    assert reading(m, "case_truncation.error_rate").value == 0


def test_all_errors_do_not_prove_truncation(monkeypatch, tmp_path):
    raw = _run_long(monkeypatch, tmp_path, [])
    assert raw["truncation_rate"] == 1
    m = produce("case_truncation", LONG, raw)
    assert reading(m, "case_truncation.error_rate").value == 1
    assert reading(m, "case_truncation.short_output_rate").reason == "no_samples"


def fixed_detail(monkeypatch, tmp_path, mode):
    if mode in ("agentic", "underfilled"):

        def run(self, samples, *, evidence, cancel_event=None):
            evidence["requests_by_user"] = [2, 2]
            evidence["nonempty_shards"] = 1 if mode == "underfilled" else 2
            return d_agentic._compute_metrics(
                sample_records(), deadline=4, evidence=evidence
            )

        monkeypatch.setattr(d_agentic.AgenticBenchTest, "_run_bench", run)
        monkeypatch.setattr(
            d_agentic, "parse_testset", lambda path: {"samples": [{}, {}]}
        )
        return exercise(
            monkeypatch,
            tmp_path,
            "agentic",
            {"dataset_path": str(tmp_path)},
            concurrency_override=2,
        )
    if mode == "case_truncation":

        def one(self, index, results):
            results[index] = [
                dict(
                    reported_tokens=100,
                    output_tokens=100,
                    passed=True,
                    finish_reason="length",
                ),
                dict(
                    reported_tokens=40,
                    output_tokens=40,
                    truncated=True,
                    finish_reason="stop",
                ),
                dict(error="transport failure", truncated=True),
            ][index]

        monkeypatch.setattr(long_output.LongOutputTest, "_run_one", one)
        return exercise(monkeypatch, tmp_path, mode, LONG, concurrency_override=3)
    if mode == "functional_acceptance":

        def checks(self):
            for key, _ in TEST_CATALOG:
                if key.startswith("d"):
                    self._record(
                        key,
                        {"d01_basic_nostream": "PASS", "d02_stream_usage": "FAIL"}.get(
                            key, "SKIP"
                        ),
                        "sample",
                    )

        monkeypatch.setattr(FunctionalAcceptanceTest, "_run_dimensions", checks)
        return exercise(
            monkeypatch,
            tmp_path,
            mode,
            dict(
                backend_style="direct",
                thinking_off_fields='{"thinking":false}',
                multimodal="off",
                run_extended=False,
                skip_tests=["d03_tool_call"],
            ),
        )
    source = tmp_path / "request.json"
    source.write_text(
        json.dumps(
            {
                "messages": [{"role": "user", "content": "test"}],
                "tools": [{"function": {"name": "example"}}],
            }
        )
    )
    config = dict(dataset_path=str(source), concurrency=1, num_requests=3)
    if mode == "tool_call_success":
        outcomes = iter(
            [
                probe.ChatOutcome(
                    ok=True, tool_calls=[dict(name="example", arguments="{}")]
                ),
                probe.ChatOutcome(
                    ok=True,
                    tool_calls=[dict(name="other", arguments="{}")],
                    finish_reason="length",
                ),
                probe.ChatOutcome(ok=False),
            ]
        )
    else:
        config.update(summarize_context=False, judge_concurrency=1)
        outcomes = iter([probe.ChatOutcome(ok=True) for _ in range(3)])
    monkeypatch.setattr(probe, "send_chat", lambda *args, **kwargs: next(outcomes))
    return exercise(monkeypatch, tmp_path, mode, config)


@pytest.mark.parametrize("mode", MODULES)
def test_fixed_worker(monkeypatch, tmp_path, mode):
    doc = fixed_detail(monkeypatch, tmp_path, mode)
    (run,) = doc["runs"]
    assert run["status"] == "done", run["error"]
    m = ModuleMeasurement.model_validate(run["measurement"])
    catalog = MetricCatalog.model_validate(doc["measurement_manifest"]["catalog"])
    m.validate_for(catalog, mode)
    assert len(m.points) == 1
    p = m.points[0]
    assert p.axes == doc["measurement_manifest"]["bindings"][0]["axes"]
    if mode == "agentic":
        assert p.axes == {"concurrency": 2}
        assert reading(m, "agentic.output_character_rate", "mean").value == 6
    elif mode == "case_truncation":
        assert p.axes == {"concurrency": 3}
        assert run["metrics_json"]["truncation_rate"] == 2 / 3
        for key in ("error_rate", "short_output_rate", "target_met_rate"):
            assert reading(m, "case_truncation." + key).value == 1 / 3
        assert reading(m, "case_truncation.output_tokens", "mean").value == 70
    elif mode == "hallucination":
        assert run["metrics_json"]["non_hallucination_rate"] is None
        assert run["score"] == 0 and run["passed"] is False
        assert reading(m, "hallucination.hallucination_rate").reason == "no_samples"
    elif mode == "tool_call_success":
        assert reading(m, "tool_call_success.valid_response_rate").value == 1 / 3
        assert reading(m, "tool_call_success.invalid_tool_call_count").value == 1
        assert reading(m, "tool_call_success.error_rate").value == 1 / 3
        assert reading(m, "tool_call_success.truncated_requests").value == 1
    else:
        assert p.axes == {}
        assert reading(m, "functional_acceptance.pass_rate").value == 0.5
        assert reading(m, "functional_acceptance.tests_skipped").value == 8
        assert (
            reading(
                m, "functional_acceptance.check_passed", check="d02_stream_usage"
            ).value
            is False
        )
        assert (
            reading(
                m, "functional_acceptance.check_passed", check="d04_reasoning"
            ).reason
            == "no_samples"
        )
        for key in ("d03_tool_call", "d05_multimodal", "t7_streaming_sse"):
            with pytest.raises(ValueError):
                catalog.resolve(
                    MetricRef(
                        instance=mode,
                        id="functional_acceptance.check_passed",
                        dimensions={"check": key},
                    )
                )


def test_underfilled_worker_keeps_diagnostics(monkeypatch, tmp_path):
    doc = fixed_detail(monkeypatch, tmp_path, "underfilled")
    (run,) = doc["runs"]
    assert run["status"] == "failed" and run["measurement"] is None
    assert run["metrics_json"]["window_evidence"]["nonempty_shards"] == 1
    assert not run["passed"] and not doc["passed"]


def test_usage_after_finish(monkeypatch, tmp_path):
    raw = _run_long(
        monkeypatch,
        tmp_path,
        [
            {"usage": {"completion_tokens": 10}},
            {"choices": [{"finish_reason": "length"}]},
            {"choices": [], "usage": {"completion_tokens": 100}},
        ],
    )
    m = produce("case_truncation", LONG, raw)
    assert reading(m, "case_truncation.output_tokens", "mean").value == 100


def test_unfinished_length_point(monkeypatch, tmp_path):
    monkeypatch.setattr(long_output.LongOutputTest, "_run_one", lambda *args: None)
    raw = _run_long(monkeypatch, tmp_path, [])
    (p,) = produce("case_truncation", LONG, raw).points
    assert p.status == "failed" and p.reason == "interrupted" and not p.readings


def judge_results(monkeypatch, verdicts):
    config = dict(
        num_requests=len(verdicts),
        concurrency=1,
        judge_concurrency=1,
        judge_model="judge",
        summarize_context=False,
    )
    responses = iter(verdicts)

    def respond(session, url, payload, timeout):
        if payload["model"] == "judge":
            text = next(responses)
            return probe.ChatOutcome(ok=text is not None, content=text or "")
        return probe.ChatOutcome(ok=True, content="target reply")

    monkeypatch.setattr(probe, "send_chat", respond)
    raw = probe.HallucinationProbe(
        api_url="http://test",
        model="mock",
        api_key="",
        request={"messages": [{"role": "user", "content": "test"}]},
        **config,
    ).run()
    return config, raw


def test_judge_unavailable_or_unparseable(monkeypatch):
    config, raw = judge_results(monkeypatch, [None, "no verdict"])
    m = produce("hallucination", config, raw)
    assert reading(m, "hallucination.judge_error_count").value == 2
    assert reading(m, "hallucination.hallucination_rate").reason == "collection_failed"


def test_only_judged_responses_count(monkeypatch):
    config, raw = judge_results(
        monkeypatch, ['{"hallucination":true}', '{"hallucination":false}', None]
    )
    m = produce("hallucination", config, raw)
    assert reading(m, "hallucination.judged_requests").value == 2
    assert reading(m, "hallucination.hallucination_rate").value == 0.5
    with pytest.raises(ValueError, match="inconsistent rate"):
        produce("hallucination", config, {**raw, "hallucination_rate": 1 / 3})
    with pytest.raises(ValueError, match="inconsistent judge population"):
        produce("hallucination", config, {**raw, "judge_error_count": 0})
    m = produce(
        "hallucination", {**config, "num_requests": 4}, {**raw, "total_requests": 4}
    )
    assert m.points[0].status == "failed"
    assert (
        reading(m, "hallucination.hallucination_rate").reason == "insufficient_coverage"
    )


def test_tool_denominator_and_interruption(monkeypatch, tmp_path):
    raw = fixed_detail(monkeypatch, tmp_path, "tool_call_success")["runs"][0][
        "metrics_json"
    ]
    config = dict(num_requests=3, concurrency=1)
    with pytest.raises(ValueError, match="inconsistent rate"):
        produce("tool_call_success", config, {**raw, "tool_call_success_rate": 0.5})
    m = produce(
        "tool_call_success", config, {**raw, "error_requests": 0, "error_rate": 0.0}
    )
    assert m.points[0].status == "failed"
    assert (
        reading(m, "tool_call_success.valid_response_rate").reason
        == "insufficient_coverage"
    )


def test_disabled_and_unexpectedly_absent_checks():
    module = "functional_acceptance"
    raw = FunctionalAcceptanceTest._summarise(SimpleNamespace(results=[]))["metrics"]
    m = produce(module, dict(run_dimensions=False, run_extended=False), raw)
    assert reading(m, "functional_acceptance.pass_rate").reason == "no_samples"
    assert all(not r.dimensions for r in m.points[0].readings)
    m = produce(module, dict(run_extended=False), raw)
    assert (
        reading(m, "functional_acceptance.pass_rate").reason == "insufficient_coverage"
    )
    assert (
        reading(
            m, "functional_acceptance.check_passed", check="d01_basic_nostream"
        ).reason
        == "collection_failed"
    )


def test_all_checks_skipped():
    results = [dict(key=k, status="SKIP") for k, _ in TEST_CATALOG]
    raw = FunctionalAcceptanceTest._summarise(SimpleNamespace(results=results))[
        "metrics"
    ]
    m = produce("functional_acceptance", {}, raw)
    assert reading(m, "functional_acceptance.pass_rate").reason == "no_samples"
    assert all(r.reason == "no_samples" for r in m.points[0].readings if r.dimensions)


def test_complete_acceptance_catalog_offline(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "requests.post", lambda *a, **kw: SimpleNamespace(status_code=503, text="{}")
    )
    doc = exercise(
        monkeypatch,
        tmp_path,
        "functional_acceptance",
        dict(
            backend_style="direct",
            thinking_off_fields='{"thinking":false}',
            multimodal="off",
        ),
    )
    (run,) = doc["runs"]
    assert run["status"] == "done", run["error"]
    m = ModuleMeasurement.model_validate(run["measurement"])
    assert reading(m, "functional_acceptance.tests_total").value == len(TEST_CATALOG)
    assert reading(m, "functional_acceptance.tests_failed").value > 0
    assert reading(m, "functional_acceptance.pass_rate").reason is None
    assert (
        len([r for r in m.points[0].readings if r.dimensions]) == len(TEST_CATALOG) - 3
    )
