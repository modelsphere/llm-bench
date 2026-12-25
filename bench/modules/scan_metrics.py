"""Normalize per-point outputs before consuming any native report or score."""

from __future__ import annotations

import json
import re

from bench.modules.base import PointObservation

STATS = ["mean", "p50", "p90", "p99"]


def _latency(key, name, description, unit):
    return dict(
        id=key,
        name=name,
        description=description,
        category="latency",
        type="float",
        min=0,
        unit=unit,
        direction="lower",
        statistics=STATS,
    )


def _ratio(key, name, description, direction="higher"):
    return dict(
        id=key,
        name=name,
        description=description,
        category="reliability",
        type="float",
        unit="ratio",
        min=0,
        max=1,
        direction=direction,
    )


GUIDE_DEFINITIONS = (
    _latency(
        "guidellm.tpot",
        "GuideLLM TPOT",
        "GuideLLM 0.7.4 request duration divided by output tokens, including first-token latency.",
        "ms/token",
    ),
    _latency(
        "guidellm.itl",
        "GuideLLM inter-token latency",
        "GuideLLM inter-token latency for successful requests in the measurement window.",
        "ms",
    ),
    _ratio(
        "guidellm.uptime",
        "GuideLLM uptime",
        "One minus errored requests divided by the GuideLLM measurement window total.",
    ),
    dict(
        id="guidellm.warmup_included",
        name="Rebuilt measurement window",
        type="boolean",
        description="The empty measurement window was rebuilt with warmup or cooldown requests.",
        category="workload",
        unit="bool",
        direction=None,
    ),
)

BFCL_DEFINITIONS = (
    _latency(
        "bfcl.answer_ttft",
        "Time to first answer token",
        "Time until answer content or a tool call, including any preceding reasoning.",
        "ms",
    ),
    _ratio(
        "bfcl.http_attempt_success_rate",
        "HTTP attempt success rate",
        "Successful generation attempts over all generation attempts, including retries.",
    ),
    _ratio(
        "bfcl.loop_rate",
        "Loop rate",
        "Fraction of cases with a capped model reply in the evaluated population.",
        "lower",
    ),
    _ratio(
        "bfcl.infra_failure_rate",
        "Infrastructure failure rate",
        "Cases ending in an infrastructure failure divided by all evaluated cases.",
        "lower",
    ),
)

RATES = ("input", "output", "total")


def plan_sweep(params):
    if params.search_mode == "auto":
        return {"auto_max_concurrency": params.search_max_concurrency}
    return {"grid": {"axis": "concurrency", "levels": params.concurrency_levels()}}


def plan_bfcl(params):
    if params.concurrency_grid:
        return {"grid": {"axis": "case_concurrency", "levels": params.concurrency_grid}}
    return {"axes": {"case_concurrency": params.concurrency}}


def describe_guidellm(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"concurrency": "integer"},
        capabilities=[
            {"id": key, "statistics": STATS}
            for key in ("ttft", "guidellm.tpot", "guidellm.itl")
        ]
        + [
            {
                "id": f"{key}_token_rate",
                "description": "GuideLLM mean for the level. Check the rebuilt-window flag.",
            }
            for key in RATES
        ]
        + [
            {"id": "output_token_rate_per_slot"},
            {"id": "guidellm.uptime"},
            {"id": "guidellm.warmup_included"},
        ],
    )


def _tasks(params):
    from bench.modules.bfcl_v4 import MANIFESTS

    return list(json.loads(MANIFESTS[params.task_set].read_text())["cases"])


def describe_bfcl(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"case_concurrency": "integer"},
        capabilities=[
            {"id": "accuracy"},
            {"id": "accuracy", "dimensions": {"task": _tasks(params)}},
            {
                "id": "ttft",
                "statistics": STATS,
                "description": "First generated token, including reasoning.",
            },
            {"id": "bfcl.answer_ttft", "statistics": STATS},
            {"id": "e2e_latency", "statistics": ["p90"]},
            {"id": "request_output_token_rate", "statistics": ["mean"]},
            {"id": "cache_hit_rate"},
            {"id": "bfcl.http_attempt_success_rate"},
            {"id": "bfcl.loop_rate"},
            {"id": "bfcl.infra_failure_rate"},
        ]
        + [
            {
                "id": f"{key}_token_rate",
                "description": "Successful generation tokens per generation wall second, excluding grading. Requires full usage coverage.",
            }
            for key in RATES
        ],
    )


def _reading(key, value, *, missing="collection_failed", **reference):
    from llm_metric_schema import Reading

    return Reading(
        id=key,
        value=value,
        **reference,
        **({"reason": missing} if value is None else {}),
    )


def _field(raw, key, source, missing="collection_failed", **reference):
    return _reading(
        key,
        raw.get(source),
        missing=missing if source in raw else "collection_failed",
        **reference,
    )


def _guide_readings(raw):
    for key, source in (
        ("ttft", "ttft"),
        ("guidellm.tpot", "tpot"),
        ("guidellm.itl", "itl"),
    ):
        for stat in STATS:
            yield _field(raw, key, f"{source}_{stat}_ms", stat=stat)
    for key in RATES:
        yield _field(raw, f"{key}_token_rate", f"{key}_tps_mean")
    yield _field(raw, "output_token_rate_per_slot", "request_output_tps")
    yield _field(raw, "guidellm.uptime", "uptime")
    yield _reading("guidellm.warmup_included", bool(raw.get("warmup_included")))


def _bfcl_readings(raw, params):
    from llm_metric_schema import convert

    yield _field(raw, "accuracy", "accuracy")
    for task in _tasks(params):
        yield _field(raw, "accuracy", f"accuracy_{task}", dimensions={"task": task})
    attempts = raw.get("http_attempt_count")
    timing_reason = (
        "no_samples"
        if attempts is not None and attempts == raw.get("request_error_count")
        else "no_stream_timing"
    )
    for key, source in (("ttft", "first_token"), ("bfcl.answer_ttft", "ttft")):
        for stat in STATS:
            yield _field(raw, key, f"{source}_{stat}_ms", timing_reason, stat=stat)
    yield _field(raw, "e2e_latency", "request_e2e_p90_ms", "no_samples", stat="p90")
    yield _field(
        raw,
        "request_output_token_rate",
        "request_output_tps",
        "insufficient_coverage",
        stat="mean",
    )
    yield _field(raw, "cache_hit_rate", "cache_hit_rate", "insufficient_coverage")
    yield _field(raw, "bfcl.http_attempt_success_rate", "uptime", "no_samples")
    for key in ("loop_rate", "infra_failure_rate"):
        yield _field(raw, f"bfcl.{key}", key)
    for key in RATES:
        src = key + "_tpm"
        value = raw.get(src)
        coverage = ("input", "output") if key == "total" else (key,)
        # Partial usage can still produce a numeric per-direction TPM in telemetry.
        # total_tpm is only emitted by BFCL when both directions have full coverage.
        if any(
            raw.get(k + "_usage_coverage", 1 if key == "total" else None) != 1
            for k in coverage
        ):
            value = None
        rate = convert(value, "token/min", "token/s") if value is not None else None
        yield _reading(
            f"{key}_token_rate",
            rate,
            missing="insufficient_coverage" if src in raw else "collection_failed",
        )


def _point(index, obs, axis, readings):
    from llm_metric_schema import Point

    return Point(
        id=index,
        phase=obs.phase,
        axes={axis: obs.level},
        status=obs.status,
        readings=list(readings),
        **({"reason": obs.reason} if obs.reason else {}),
    )


def measure_guidellm(params, result):
    from llm_metric_schema import GuideLLMAutoMeasurement, ModuleMeasurement

    if getattr(params, "search_mode", None) == "auto":
        if not result.search_extension:
            raise ValueError("missing search trace")
    elif getattr(params, "search_mode", None) == "grid":
        result.observations = []
        observed = {
            int(k[1:]): v for k, v in result.metrics.items() if re.fullmatch(r"c\d+", k)
        }
        for level in params.concurrency_levels():
            if level in observed:
                result.observations.append(
                    PointObservation(level, "measure", observed.pop(level))
                )
        if observed:
            raise ValueError("unexpected GuideLLM grid level")
    else:
        raw = result.metrics
        levels = {int(m[1]) for k in raw if (m := re.search(r"_c(\d+)$", k))}
        if (levels and levels != {params.concurrency}) or raw.get(
            "reported_concurrency", params.concurrency
        ) != params.concurrency:
            raise ValueError("unexpected GuideLLM concurrency")
        result.observations = [PointObservation(params.concurrency, "measure", raw)]
        if result.error:
            result.observations[0].status = "failed"
            result.observations[0].reason = "module_error"

    points = []
    for index, obs in enumerate(result.observations, 1):
        raw = obs.metrics
        if raw.get("empty_window"):
            obs.status, obs.reason = "failed", "no_samples"
        if obs.phase == "measure" and raw.get("truncated") is not None:
            obs.details["truncated"] = bool(raw["truncated"])
        for field in ("duration_seconds", "measured_requests", "warmup_included"):
            if field in raw:
                obs.details[field] = raw[field]
        if obs.status == "completed":
            readings = _guide_readings(raw)
            if (
                obs.phase == "measure"
                and result.metrics.get(
                    "reported_concurrency", getattr(params, "concurrency", None)
                )
                == obs.level
            ):
                result.reported_point_id = index
        else:
            readings = (
                [_field(raw, "guidellm.uptime", "uptime")] if "uptime" in raw else []
            )
        points.append(_point(index, obs, "concurrency", readings))
    if getattr(params, "search_mode", None) == "auto":
        return GuideLLMAutoMeasurement(
            version=1, points=points, extension=result.search_extension
        )
    return ModuleMeasurement(version=1, points=points)


def measure_bfcl(params, result):
    from llm_metric_schema import ModuleMeasurement

    if result.error and not result.observations:
        diagnostic = result.metrics.get("diagnostic") or {}
        if params.concurrency_grid or diagnostic.get("phase") in ("setup", "select"):
            return None  # No case generation started.
    if not params.concurrency_grid:
        raw = result.metrics
        status = (
            (raw.get("diagnostic") or {}).get("status", "failed")
            if result.error
            else "completed"
        )
        if not result.observations:
            result.observations = [
                PointObservation(
                    params.concurrency,
                    "measure",
                    raw,
                    status,
                    status if result.error else None,
                )
            ]
        if not result.error:
            result.reported_point_id = 1
    points = []
    for index, obs in enumerate(result.observations, 1):
        readings = (
            _bfcl_readings(obs.metrics, params)
            if obs.status == "completed" or obs.metrics.keys() - {"diagnostic"}
            else []
        )
        points.append(_point(index, obs, "case_concurrency", readings))
    return ModuleMeasurement(version=1, points=points)
