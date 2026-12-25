"""OpenCompass runs one suite per point. Task and sample prefix belong to readings."""

from __future__ import annotations

from bench.modules.opencompass import _ALL_BENCHMARKS

# The runner's configuration fields predate the current task names. Verify both K
# values against its per-task result before assigning a measurement reference.
_SUFFIX = {
    "aime2025": "aime",
    "gpqa_diamond": "gpqa",
    "mmlu_pro": "mmlu",
    "livecodebench_v6": "lcb",
    "longbench_v2": "longbench",
}


def _ratio(key, name, description, *, quality=False):
    return dict(
        id=f"opencompass.{key}",
        name=name,
        description=description,
        category="quality" if quality else "reliability",
        type="float",
        unit="ratio",
        min=0,
        max=1,
        direction="higher" if quality else "lower",
        dimensions={"task": "string", "k": "integer"}
        if quality
        else {"task": "string"},
    )


OPENCOMPASS_DEFINITIONS = (
    _ratio(
        "avg_at_k",
        "Avg@K",
        "Average across items of the fraction correct among each item's first K draws. "
        "Failed draws score zero. A task without any response has no quality reading.",
        quality=True,
    ),
    _ratio(
        "pass_at_k",
        "Pass@K",
        "Fraction of items with any correct answer in the first K draws, in sample index order.",
        quality=True,
    ),
    _ratio(
        "cutoff_rate",
        "Cut-off rate",
        "Draws ending at the length limit divided by all draws, including failed requests.",
    ),
    _ratio(
        "failed_request_rate",
        "Failed request rate",
        "Draws failing during inference or evaluation divided by all draws.",
    ),
    dict(
        id="opencompass.refit_samples",
        name="Refitted samples",
        description="Completed draws with a shortened prompt after a context overflow.",
        category="workload",
        type="integer",
        unit="count",
        min=0,
        direction="lower",
        dimensions={"task": "string"},
    ),
    dict(
        id="opencompass.tpot",
        name="Decode time per output token",
        description="Mean time from first to last streamed delta divided per request by "
        "completion tokens minus one. Only requests with at least two tokens contribute.",
        category="latency",
        type="float",
        unit="ms/token",
        min=0,
        direction="lower",
        statistics=["mean"],
    ),
    dict(
        id="opencompass.generated_tokens",
        name="Generated tokens",
        description="Reported completion tokens across all successful draws in the suite.",
        category="workload",
        type="integer",
        unit="token",
        min=0,
        direction=None,
    ),
)


def _tasks(params):
    selected = set(params.selected_benchmarks)
    if not selected or selected.difference(_ALL_BENCHMARKS):
        raise ValueError("expected known OpenCompass tasks")
    for task in _ALL_BENCHMARKS:
        if task in selected:
            suffix = _SUFFIX.get(task, task)
            yield (
                task,
                getattr(params, f"avg_k_{suffix}"),
                getattr(params, f"pass_k_{suffix}"),
            )


def describe_opencompass(params):
    from llm_metric_schema import ModuleMetrics

    capabilities = []
    tasks = list(_tasks(params))
    for task, avg_k, pass_k in tasks:
        # A row per task avoids advertising another task's K via a Cartesian product.
        for key, k in (("avg_at_k", avg_k), ("pass_at_k", pass_k)):
            capabilities.append(
                dict(id=f"opencompass.{key}", dimensions={"task": [task], "k": [k]})
            )
    for key in ("cutoff_rate", "failed_request_rate", "refit_samples"):
        capabilities.append(
            dict(id=f"opencompass.{key}", dimensions={"task": [t for t, _, _ in tasks]})
        )
    capabilities.extend(
        [
            dict(id="request_output_token_rate", statistics=["mean"]),
            dict(
                id="output_token_rate",
                description="Suite output tokens divided by summed task wall time, "
                "including grading inside the worker pool.",
            ),
            dict(id="opencompass.generated_tokens"),
        ]
    )
    if params.stream:
        capabilities.extend(
            [
                dict(
                    id="ttft",
                    statistics=["mean"],
                    description="First streamed content or reasoning delta.",
                ),
                dict(id="opencompass.tpot", statistics=["mean"]),
            ]
        )
    return ModuleMetrics(axes={"max_workers": "integer"}, capabilities=capabilities)


def _read(metric, data, source, why=None, **ref):
    from llm_metric_schema import Reading

    value = data.get(source) if not why else None
    if value is None:
        return Reading(id=metric, value=None, reason=why or "collection_failed", **ref)
    return Reading(id=metric, value=value, **ref)


def _task_missing(detail, interrupted):
    if detail.get("skipped"):
        return "no_samples"
    if detail.get("canceled") or (not detail and interrupted):
        return "insufficient_coverage"
    if not detail or "error" in detail:
        return "collection_failed"
    return None


def _task_readings(task, avg_k, pass_k, detail, missing):
    dims = {"task": task}
    reported = (detail.get("avg_k"), detail.get("pass_k"))
    if not missing and (
        not all(type(k) is int for k in reported) or reported != (avg_k, pass_k)
    ):
        raise ValueError("OpenCompass sample prefixes differ from the frozen plan")
    # A degraded judge cannot substantiate either score. Keep the original report
    # (including HLE fallback grades) and independent request telemetry intact.
    degraded = any(
        detail.get(k) for k in ("judge_failures", "judge_unparsed", "judge_fallbacks")
    )
    quality = missing
    if not missing and detail.get("failed_request_rate") == 1:
        # There was no model answer. The legacy zero stays in the native report.
        quality = "collection_failed"
    elif not missing and degraded:
        quality = "insufficient_coverage"
    yield _read(
        "opencompass.avg_at_k",
        detail,
        "score",
        quality,
        dimensions={**dims, "k": avg_k},
    )
    yield _read(
        "opencompass.pass_at_k",
        detail,
        "pass_at_k",
        quality,
        dimensions={**dims, "k": pass_k},
    )
    for key in ("cutoff_rate", "failed_request_rate", "refit_samples"):
        yield _read(f"opencompass.{key}", detail, key, missing, dimensions=dims)


def _suite_readings(params, raw, completed, missing):
    perf = raw.get("perf") or {}
    summaries = [d.get("perf") or {} for d in completed]
    problem = None
    if missing:
        # A canceled task may have contributed partial statistics to native perf.
        if completed:
            problem = "insufficient_coverage"
        elif "collection_failed" in missing:
            problem = "collection_failed"
        elif "insufficient_coverage" in missing:
            problem = "insufficient_coverage"
        else:
            problem = "no_samples"
    elif not all(summaries) or any(
        d.get("total_samples") is None or d.get("failed_requests") is None
        for d in completed
    ):
        problem = "collection_failed"
    elif all(d["total_samples"] == d["failed_requests"] for d in completed):
        problem = "no_samples"
    usage = problem
    if not all(p.get("exact_tokens") is True for p in summaries):
        usage = usage or "insufficient_coverage"
    rate = usage or ("no_samples" if perf.get("gen_tokens") == 0 else None)
    yield _read("opencompass.generated_tokens", perf, "gen_tokens", usage)
    yield _read("output_token_rate", perf, "service_tps", rate)
    yield _read("request_output_token_rate", perf, "output_tps", rate, stat="mean")
    if not params.stream:
        return
    timing = problem
    if not all(p.get("timing_complete") is True for p in summaries):
        timing = timing or (
            "no_stream_timing"
            if not any(p.get("n_ttft") for p in summaries)
            else "insufficient_coverage"
        )
    elif not any(p.get("n_ttft") for p in summaries):
        timing = timing or "no_samples"
    yield _read("ttft", perf, "ttft_mean_ms", timing, stat="mean")
    decode = timing or usage
    if not any(p.get("has_decode_samples") for p in summaries):
        decode = decode or "no_samples"
    yield _read("opencompass.tpot", perf, "tpot_mean_ms", decode, stat="mean")


def measure_opencompass(params, result):
    from llm_metric_schema import ModuleMeasurement, Point

    raw = result.metrics
    if result.error and not raw:
        return None
    tasks = list(_tasks(params))
    details = raw.get("details") or {}
    if details.keys() - {t for t, _, _ in tasks}:
        raise ValueError("unexpected OpenCompass task")
    interrupted = raw.get("timed_out") or any(
        d.get("canceled") for d in details.values()
    )
    readings, completed, missing = [], [], []
    for task, avg_k, pass_k in tasks:
        detail = details.get(task, {})
        why = _task_missing(detail, interrupted)
        if why:
            missing.append(why)
        else:
            completed.append(detail)
        readings.extend(_task_readings(task, avg_k, pass_k, detail, why))
    readings.extend(_suite_readings(params, raw, completed, missing))
    # The native infrastructure gate is evaluated after task measurements.
    return ModuleMeasurement(
        version=1,
        points=[
            Point(
                id=1,
                phase="measure",
                axes={"max_workers": params.max_workers},
                status="completed",
                readings=readings,
            )
        ],
    )
