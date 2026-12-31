"""Run the task and sampling loops, replacing datasets and HTTP responses only."""

import json
from unittest.mock import MagicMock

import pytest
import requests
from fastapi import HTTPException
from llm_metric_schema import MetricCatalog, MetricRef, ModuleMeasurement

from app.core.execution import SnapshotError, definition, definition_digest, submitted_modules
from app.core.metric_catalog import snapshot
from bench.modules import get_module
from bench.modules.base import ModuleResult
from bench.modules.catalog import build_catalog
from bench.tests.functional import opencompass as oc
from test_execution_snapshot import make_bench, submit
from test_metric_catalog import PREVIEW, catalog_api, draft
from test_replay_measurement import reading, seal
from test_scan_measurements import exercise

MODULE = get_module("opencompass")
AIME = {"selected_benchmarks": ["aime2025"], "avg_k_aime": 2, "pass_k_aime": 3}
TASK = {"task": "aime2025"}


def test_catalog_by_task_k_and_stream():
    client, *_ = catalog_api()
    nonstream = {"selected_benchmarks": ["hle"], "stream": False}
    bench = make_bench(
        ("opencompass", {**AIME, "selected_benchmarks": ["gpqa_diamond", "aime2025"]}),
        ("opencompass", nonstream),
    )
    reply = client.post(PREVIEW, json=draft(bench))
    assert reply.status_code == 200, reply.text
    catalog = MetricCatalog.model_validate(reply.json()["metric_catalog"])
    for task, prefix in (("aime2025", 2), ("gpqa_diamond", 8)):
        catalog.resolve(
            MetricRef(
                instance="opencompass",
                id="opencompass.avg_at_k",
                dimensions={"task": task, "k": prefix},
            )
        )
    with pytest.raises(ValueError):
        catalog.resolve(
            MetricRef(
                instance="opencompass",
                id="opencompass.avg_at_k",
                dimensions={**TASK, "k": 8},
            )
        )
    for key in ("ttft", "opencompass.tpot"):
        catalog.resolve(MetricRef(instance="opencompass", id=key, stat="mean"))
        with pytest.raises(ValueError):
            catalog.resolve(MetricRef(instance="opencompass#2", id=key, stat="mean"))
    with pytest.raises(ValueError):
        catalog.resolve(
            MetricRef(
                instance="opencompass#2",
                id="opencompass.pass_at_k",
                dimensions={**TASK, "k": 3},
            )
        )


@pytest.mark.parametrize("selected", [[], ["aime2025", "refit_samples"]])
def test_no_silent_task_filtering_on_preview(selected):
    client, *_ = catalog_api()
    bench = make_bench(("opencompass", {"selected_benchmarks": selected}))
    assert client.post(PREVIEW, json=draft(bench)).status_code == 422


def test_collector_is_pinned_only_on_new_seals(monkeypatch, tmp_path):
    bench = make_bench(("opencompass", AIME))
    legacy = definition(bench)
    seal(bench)
    sub, runs = submit(monkeypatch, bench)
    assert submitted_modules(sub, runs)[0].measurement_binding
    changed = tmp_path / "changed.py"
    changed.write_text("# changed collector")
    monkeypatch.setattr(MODULE, "measurement_sources", (changed,))
    with pytest.raises(SnapshotError, match="measurement implementation"):
        submitted_modules(sub, runs)
    assert definition(make_bench(("opencompass", AIME))) == legacy


@pytest.mark.parametrize("layout", ["pre_catalog", "pre_versions", "no_producer"])
@pytest.mark.parametrize("tasks", [None, ["gpqa_diamond"], ["gpqa_diamond", "ifeval"], ["ifeval"]])
def test_unversioned_opencompass_pins_only_gpqa(monkeypatch, tmp_path, layout, tasks):
    params = {} if tasks is None else {"selected_benchmarks": tasks}
    bench = make_bench(("opencompass", params))
    if layout != "pre_catalog":
        catalog = snapshot(bench.modules)
        if layout == "pre_versions":
            del catalog["measurement_versions"]
        else:
            catalog["measurement_versions"] = [None]
        bench.metric_catalog_json = catalog

    # A legacy API covered only the module wrapper. Keep both its seal and its
    # queued snapshot to exercise the API and the worker independently.
    with monkeypatch.context() as old:
        old.setattr(MODULE, "measurement_sources", ())
        bench.sealed_digest = definition_digest(definition(bench))
        sub, runs = submit(old, bench)

    if tasks == ["ifeval"]:
        assert definition_digest(definition(bench)) == bench.sealed_digest
        assert submitted_modules(sub, runs)[0].measurement_binding is None
        return
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, bench)
    assert exc.value.status_code == 409
    with pytest.raises(SnapshotError, match="module implementation"):
        submitted_modules(sub, runs)

    # The shared file's content must stay pinned on subsequent changes too.
    bench.sealed_digest = definition_digest(definition(bench))
    current, runs = submit(monkeypatch, bench)
    assert submitted_modules(current, runs)[0].measurement_binding is None
    with monkeypatch.context() as old:
        old.setattr(MODULE, "measurement_sources", ())
        with pytest.raises(SnapshotError, match="module implementation"):
            submitted_modules(current, runs)
    changed = tmp_path / "changed.py"
    changed.write_text("# changed grading")
    monkeypatch.setattr(MODULE, "measurement_sources", (changed,))
    assert definition_digest(definition(bench)) != bench.sealed_digest
    with pytest.raises(SnapshotError, match="module implementation"):
        submitted_modules(current, runs)


def response(answer, mode):
    if mode == "failure":
        raise TimeoutError
    resp = MagicMock(status_code=200)
    usage = {"completion_tokens": 1 if mode == "single" else 11}
    if mode in ("ignored", "nonstream"):
        resp.headers = {"content-type": "application/json"}
        body = {"choices": [{"message": {"content": answer}}], "usage": usage}
        resp.text = json.dumps(body)
        resp.json.return_value = body
    else:
        resp.headers = {"content-type": "text/event-stream"}
        chunks = [{"choices": [{"delta": {"content": answer}}]}]
        if mode != "single":
            chunks.insert(0, {"choices": [{"delta": {"reasoning_content": "reason"}}]})
        if mode != "estimated":
            chunks.append({"usage": usage})
        resp.iter_lines.return_value = ["data: " + json.dumps(c) for c in chunks]
    return resp


def opencompass_detail(monkeypatch, tmp_path, mode):
    # One worker preserves the response order. Use actual per-draw grading, the
    # real wrapper and a submission-level override of the configured worker cap.
    config = {**AIME, "max_workers": 7, "stream": mode != "nonstream"}
    if mode == "failure":
        config["max_failed_request_rate"] = 0.1
    monkeypatch.setattr(
        oc,
        "_load_aime2025",
        lambda *_: [{"question": "Six times seven?", "answer": "42"}],
    )
    answers = iter(("1", "2", "42"))

    def reply(*args, **kwargs):
        answer = next(answers)
        assert kwargs["stream"] == config["stream"]
        kind = "ignored" if mode == "partial" and answer == "1" else mode
        return response(answer, kind)

    monkeypatch.setattr(requests, "post", reply)
    return exercise(
        monkeypatch, tmp_path, "opencompass", config, concurrency_override=1
    )


@pytest.mark.parametrize(
    "mode", ["ok", "estimated", "ignored", "nonstream", "single", "partial", "failure"]
)
def test_worker_detail(monkeypatch, tmp_path, mode):
    doc = opencompass_detail(monkeypatch, tmp_path, mode)
    (run,) = doc["runs"]
    assert run["measurement"], run["error"]
    assert run["concurrency_override"] == dict(
        param="max_workers", original=7, requested=1, effective=1
    )
    assert doc["measurement_manifest"]["bindings"] == [
        {"run_id": run["id"], "axes": {"max_workers": 1}}
    ]
    measurement = ModuleMeasurement.model_validate(run["measurement"])
    measurement.validate_for(
        MetricCatalog.model_validate(doc["measurement_manifest"]["catalog"]),
        "opencompass",
    )
    assert measurement.points[0].axes == {"max_workers": 1}
    avg = reading(measurement, "opencompass.avg_at_k", k=2, **TASK)
    assert reading(measurement, "opencompass.refit_samples", **TASK).value == 0
    if mode == "failure":
        assert run["status"] == "failed"
        assert (
            avg.reason == "collection_failed" and run["metrics_json"]["aime2025"] == 0
        )
        assert reading(measurement, "opencompass.pass_at_k", k=3, **TASK).value is None
        assert (
            reading(measurement, "opencompass.failed_request_rate", **TASK).value == 1
        )
        assert reading(measurement, "output_token_rate").reason == "no_samples"
        return
    assert run["status"] == "done"
    assert avg.value == 0
    assert reading(measurement, "opencompass.pass_at_k", k=3, **TASK).value == 1
    raw = run["metrics_json"]
    assert raw["scores"]["aime2025"] == 0 and raw["pass_at_k"]["aime2025"] == 1
    service = reading(measurement, "output_token_rate")
    request = reading(measurement, "request_output_token_rate", "mean")
    tokens = reading(measurement, "opencompass.generated_tokens")
    if mode == "estimated":
        assert raw["gen_tokens"] == 6 and raw["service_tps"] > 0
        assert all(
            r.reason == "insufficient_coverage" for r in [service, request, tokens]
        )
    else:
        assert tokens.value == (3 if mode == "single" else 33)
        assert (
            service.value == raw["service_tps"] and request.value == raw["output_tps"]
        )
    if mode == "nonstream":
        assert not {"ttft", "opencompass.tpot"} & {
            r.id for r in measurement.points[0].readings
        }
        return
    ttft = reading(measurement, "ttft", "mean")
    tpot = reading(measurement, "opencompass.tpot", "mean")
    if mode == "ignored":
        assert ttft.reason == tpot.reason == "no_stream_timing"
    elif mode == "partial":
        assert ttft.reason == tpot.reason == "insufficient_coverage"
    else:
        assert ttft.value is not None
        if mode == "ok":
            assert tpot.value is not None
        else:
            assert tpot.reason == (
                "no_samples" if mode == "single" else "insufficient_coverage"
            )


def produce(config, details, **extra):
    params = MODULE.ParamsSchema(**config)
    raw = {"details": details, "perf": oc._aggregate_perf(details), **extra}
    result = MODULE.measurement_provider(params, ModuleResult(metrics=raw))
    catalog = build_catalog(make_bench(("opencompass", config)).modules)
    result.validate_for(catalog, "opencompass")
    return result


def sample_task(**changes):
    detail = dict(
        avg_k=1,
        pass_k=1,
        score=1.0,
        pass_at_k=1.0,
        total_samples=2,
        cutoff_rate=0,
        failed_request_rate=0,
        refit_samples=0,
        failed_requests=0,
        perf=dict(
            exact_tokens=True,
            timing_complete=True,
            has_decode_samples=True,
            n_ttft=2,
            ttft_ms_mean=1000,
            n_tpot=2,
            tpot_ms_mean=100,
            output_tps_mean=55,
            n_out_tps=2,
            completion_tokens_total=160,
            elapsed_s=2,
        ),
    )
    return {**detail, **changes}


def test_raw_scale_and_count_are_never_inferred_from_flat_keys():
    config = {"selected_benchmarks": ["longbench_v2"]}
    task = {"task": "longbench_v2"}
    m = produce(
        config,
        {"longbench_v2": sample_task(refit_samples=4, total_samples=4)},
        longbench_v2=99,
        refit_samples=0.04,
        other_task=65,
    )
    assert reading(m, "opencompass.avg_at_k", **task, k=1).value == 1
    assert reading(m, "opencompass.refit_samples", **task).value == 4
    assert reading(m, "request_output_token_rate", "mean").value == 55
    assert reading(m, "output_token_rate").value == 80
    assert reading(m, "opencompass.tpot", "mean").value == 100
    assert not any(r.id == "accuracy" for r in m.points[0].readings)
    with pytest.raises(ValueError, match="out of range"):
        produce(config, {"longbench_v2": sample_task(score=83)})
    with pytest.raises(ValueError, match="sample prefixes"):
        produce(config, {"longbench_v2": sample_task(avg_k=2)})
    with pytest.raises(ValueError, match="unexpected OpenCompass task"):
        produce(config, {"hle": sample_task()})


@pytest.mark.parametrize(
    "partial,reason",
    [
        ({"canceled": True}, "insufficient_coverage"),
        ({"skipped": True}, "no_samples"),
        ({"error": "source unavailable"}, "collection_failed"),
        (None, "insufficient_coverage"),
    ],
)
def test_suite_partial_results(partial, reason):
    config = {"selected_benchmarks": ["ifeval", "hle"]}
    tasks = {"ifeval": sample_task()}
    if partial is not None:
        tasks["hle"] = partial
    m = produce(config, tasks, timed_out=partial is None)
    assert reading(m, "opencompass.avg_at_k", task="ifeval", k=1).value == 1.0
    assert reading(m, "opencompass.pass_at_k", task="hle", k=1).reason == reason
    assert reading(m, "output_token_rate").reason == "insufficient_coverage"


@pytest.mark.parametrize(
    "task,issue",
    [
        ("simpleqa", "judge_unparsed"),
        ("simpleqa", "judge_failures"),
        ("hle", "judge_fallbacks"),
    ],
)
def test_degraded_grader_cannot_substantiate_quality(task, issue):
    config = {"selected_benchmarks": [task]}
    m = produce(config, {task: sample_task(**{issue: 1})})
    assert (
        reading(m, "opencompass.avg_at_k", task=task, k=1).reason
        == "insufficient_coverage"
    )
    assert (
        reading(m, "opencompass.pass_at_k", task=task, k=1).reason
        == "insufficient_coverage"
    )
    assert reading(m, "opencompass.failed_request_rate", task=task).value == 0
    assert reading(m, "output_token_rate").value == 80


def test_no_data_is_distinct_from_loader_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(oc, "_load_aime2025", lambda *_: [])

    def broken(*args):
        raise FileNotFoundError("no file")

    monkeypatch.setattr(oc, "_load_gpqa_diamond", broken)
    doc = exercise(
        monkeypatch,
        tmp_path,
        "opencompass",
        {"selected_benchmarks": ["aime2025", "gpqa_diamond"]},
    )
    m = ModuleMeasurement.model_validate(doc["runs"][0]["measurement"])
    assert (
        reading(m, "opencompass.avg_at_k", task="aime2025", k=32).reason == "no_samples"
    )
    assert (
        reading(m, "opencompass.avg_at_k", task="gpqa_diamond", k=8).reason
        == "collection_failed"
    )
    assert reading(m, "opencompass.generated_tokens").reason == "collection_failed"


def test_actual_sampling_mapping_of_every_task(monkeypatch, tmp_path):
    configured = {
        f"{key}_k_{suffix}": 2 + index * 2 + off
        for index, suffix in enumerate(
            ("aime", "gpqa", "ifeval", "mmlu", "hle", "lcb", "simpleqa", "longbench")
        )
        for off, key in enumerate(("avg", "pass"))
    }
    params = MODULE.ParamsSchema(**configured)
    for task in params.selected_benchmarks:

        def runner(*args, avg_k, pass_k, **kwargs):
            return sample_task(avg_k=avg_k, pass_k=pass_k)

        monkeypatch.setattr(oc, "_run_" + task, runner)
    doc = exercise(monkeypatch, tmp_path, "opencompass", configured)
    (run,) = doc["runs"]
    assert run["status"] == "done", run["error"]
    m = ModuleMeasurement.model_validate(run["measurement"])
    assert len([r for r in m.points[0].readings if r.id == "opencompass.avg_at_k"]) == 8


def test_pre_provider_catalog_does_not_acquire_a_measurement(monkeypatch):
    bench = make_bench(("opencompass", AIME))
    with monkeypatch.context() as patch:
        patch.setattr(MODULE, "metric_provider", None)
        patch.setattr(MODULE, "measurement_provider", None)
        seal(bench)
    sub, runs = submit(monkeypatch, bench)
    assert "measurement_manifest" not in sub.execution_snapshot_json
    (mod,) = submitted_modules(sub, runs)
    assert mod.measurement_binding is None


def test_zero_output_is_not_unknown_usage(monkeypatch, tmp_path):
    monkeypatch.setattr(
        oc, "_load_aime2025", lambda *_: [{"question": "Q", "answer": "1"}]
    )
    monkeypatch.setattr(
        oc,
        "_chat_complete",
        lambda *a, **kw: ("", {"completion_tokens": 0, "finish_reason": "length"}),
    )
    doc = exercise(monkeypatch, tmp_path, "opencompass", AIME)
    m = ModuleMeasurement.model_validate(doc["runs"][0]["measurement"])
    assert reading(m, "opencompass.generated_tokens").value == 0
    assert reading(m, "opencompass.cutoff_rate", **TASK).value == 1
    assert reading(m, "opencompass.failed_request_rate", **TASK).value == 0
    assert reading(m, "ttft", "mean").reason == "no_samples"
