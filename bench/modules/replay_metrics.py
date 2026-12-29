"""Replay evidence. Keep the adapter outside the pinned legacy execution source."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from llm_metric_schema import ModuleMeasurement, ModuleMetrics

from bench.modules.point_metrics import count as count_definition
from bench.tests.functional.replay import TTFT_INPUT_BUCKETS

# Keep registration importable by the standalone CLI without the platform package.
COUNT = "replay.ttft_sample_count"
LATE = "replay.fell_behind"
CLIENT_RETRIED = "replay.client_retried_requests"
ORIGIN_RETRIED = "replay.origin_retried_requests"
REPLAY_DEFINITIONS = (
    count_definition(
        CLIENT_RETRIED,
        "Requests retried by the replay client",
        "Measured requests sent more than once in this replay. Extra sends count separately.",
    ),
    count_definition(
        ORIGIN_RETRIED,
        "Production retries",
        "Measured requests marked as retried by the recorded production workload. "
        "Requires timing origin annotations.",
    ),
    {
        "id": "replay.unfinished_rate",
        "category": "reliability",
        "name": "Unfinished requests",
        "description": "Requests without a finish marker divided by attempted requests.",
        "type": "float",
        "unit": "ratio",
        "min": 0,
        "max": 1,
        "direction": "lower",
    },
    {
        "id": COUNT,
        "category": "workload",
        "name": "TTFT sample count",
        "description": "Successful requests with TTFT and known positive input length in this bucket.",
        "type": "integer",
        "unit": "count",
        "min": 0,
        "direction": None,
        "dimensions": {"input_length_bucket": "string"},
    },
    {
        "id": LATE,
        "category": "reliability",
        "name": "Replay fell behind",
        "description": "The client's measured P99 send lag exceeded the configured limit.",
        "type": "boolean",
        "unit": "bool",
        "direction": None,
    },
)


def describe_replay(params) -> ModuleMetrics:
    from llm_metric_schema import MetricCapability, ModuleMetrics

    timed = params.schedule == "timed"
    buckets = {"input_length_bucket": [b[0] for b in TTFT_INPUT_BUCKETS]}
    metrics = [
        MetricCapability(
            id="ttft",
            statistics=["mean", "p50", "p90", "p99"],
            description=(
                "First content, reasoning, tool call or text delta. "
                + (
                    "Measured from scheduled send."
                    if timed
                    else "Measured from request start."
                )
            ),
        ),
        MetricCapability(
            id="ttft",
            statistics=["mean", "p50", "p90"],
            dimensions=buckets,
            description="Successful requests with known positive prompt token counts.",
        ),
        MetricCapability(id=COUNT, dimensions=buckets),
        MetricCapability(id=CLIENT_RETRIED),
        MetricCapability(
            id="request_output_token_rate", statistics=["mean", "p10", "p50", "p90"]
        ),
        MetricCapability(
            id="request_prefill_token_rate", statistics=["mean", "p10", "p50", "p90"]
        ),
        MetricCapability(
            id="success_rate", description="Excludes requests never dispatched."
        ),
        MetricCapability(id="cache_hit_rate"),
        MetricCapability(id="replay.unfinished_rate"),
        MetricCapability(
            id="e2e_latency",
            statistics=["mean", "p50", "p90", "p99"] if timed else ["p50", "p90", "p99"],
            description="From scheduled send, including lag."
            if timed
            else "From request start, including retries.",
        ),
    ]
    if timed:
        metrics.extend(
            [
                MetricCapability(id=LATE),
                MetricCapability(id=ORIGIN_RETRIED),
                MetricCapability(
                    id="equivalent_token_rate",
                    description=(
                        "Prompt plus completion tokens. Weighted by time at each "
                        "production concurrency. Requires measured and logged coverage."
                    ),
                ),
                MetricCapability(
                    id="schedule_lag",
                    statistics=["p99"],
                    description="All dispatched requests, including warm-up.",
                ),
            ]
        )
    else:
        windows = ["full_run"]
        if params.steady_state_only:
            windows.append("steady_state")
        for key in (
            "input_token_rate",
            "output_token_rate",
            "cached_input_token_rate",
            "uncached_input_token_rate",
        ):
            metrics.append(
                MetricCapability(
                    id=key,
                    dimensions={"window": windows},
                    description=(
                        "Steady state requires a fully occupied window. "
                        "Throughput is prorated by overlap with that window."
                    )
                    if params.steady_state_only
                    else None,
                )
            )
    if params.judge_enable and params.judge_sample_rate > 0:
        for key in (
            "judge_good_acc_rate",
            "judge_poor_rate",
            "judge_halluc_clear_rate",
        ):
            metrics.append(
                MetricCapability(
                    id=key,
                    description=(
                        "Kept samples include assessed replies and tool calls. Failed judgements are excluded."
                    ),
                )
            )
    return ModuleMetrics(
        axes={} if timed else {"concurrency": "integer"}, capabilities=metrics
    )


def measure_replay(params, result) -> ModuleMeasurement:
    """Convert only documented native fields. No suffix guessing or fallback window."""
    from llm_metric_schema import ModuleMeasurement, Point, Reading, convert

    raw = result.metrics
    timed = params.schedule == "timed"
    axes = {} if timed else {"concurrency": params.concurrency}
    readings = []

    def put(key, value, stat=None, dims=None, reason="collection_failed"):
        item = {"id": key, "value": value}
        if stat:
            item["stat"] = stat
        if dims:
            item["dimensions"] = dims
        if value is None:
            item["reason"] = reason
        readings.append(Reading(**item))

    def field(key, src, stat=None, *, reason="no_samples", dims=None, unit=None):
        value = raw.get(src)
        if src not in raw:
            reason = "collection_failed"
        if unit and value is not None:
            value = convert(value, *unit)
        put(key, value, stat, dims, reason)

    if not result.error and not raw:
        raise ValueError("Replay returned no metrics")
    if raw:
        for stat in ("mean", "p50", "p90", "p99"):
            field(
                "ttft",
                f"ttft_{stat}_ms",
                stat,
                reason="no_stream_timing"
                if raw.get("successful_requests")
                else "no_samples",
            )
        for bucket, *_ in TTFT_INPUT_BUCKETS:
            dims = {"input_length_bucket": bucket}
            count = raw.get(f"ttft_{bucket}_count")
            put(COUNT, count, dims=dims)
            for native, stat in (("avg", "mean"), ("p50", "p50"), ("p90", "p90")):
                src = f"ttft_{bucket}_{native}_ms"
                if count == 0 and raw.get(src) is not None:
                    raise ValueError("Replay reported TTFT for an empty bucket")
                field(
                    "ttft",
                    src,
                    stat,
                    dims=dims,
                    reason="no_samples" if count == 0 else "collection_failed",
                )
        for stat in ("mean", "p10", "p50", "p90"):
            field("request_output_token_rate", f"output_tps_{stat}", stat)
            field("request_prefill_token_rate", f"input_tps_{stat}", stat)
        field(CLIENT_RETRIED, "client_retried_requests", reason="collection_failed")
        if raw.get("attempted_requests") == 0:
            put("success_rate", None, reason="no_samples")
            put("replay.unfinished_rate", None, reason="no_samples")
        else:
            field("success_rate", "uptime", reason="collection_failed")
            field("replay.unfinished_rate", "unfinished_rate", reason="collection_failed")
        field("cache_hit_rate", "cache_hit_rate", reason="insufficient_coverage")
        for stat in (("p50", "p99") if timed else ("p50", "p90", "p99")):
            field("e2e_latency", f"total_time_{stat}_ms", stat)
        if timed:
            field(ORIGIN_RETRIED, "origin_retried_requests", reason="insufficient_coverage")
            for stat in ("mean", "p90"):
                field("e2e_latency", f"e2e_{stat}_ms", stat)
            field(
                "equivalent_token_rate",
                "equivalent_tpm",
                reason="insufficient_coverage",
                unit=("token/min", "token/s"),
            )
            field("schedule_lag", "schedule_lag_p99_s", "p99", unit=("s", "ms"))
            late = raw.get("fell_behind")
            if raw.get("schedule_lag_p99_s") is None:
                put(
                    LATE,
                    None,
                    reason="no_samples"
                    if "schedule_lag_p99_s" in raw
                    else "collection_failed",
                )
            else:
                put(LATE, bool(late) if type(late) is int and late in (0, 1) else late)
        else:
            for key, src in (
                ("input_token_rate", "input_tpm"),
                ("output_token_rate", "output_tpm"),
                ("cached_input_token_rate", "cached_tpm"),
                ("uncached_input_token_rate", "uncached_input_tpm"),
            ):
                windows = (
                    ["full_run", "steady_state"]
                    if params.steady_state_only
                    else ["full_run"]
                )
                for window in windows:
                    dims = {"window": window}
                    if (
                        window == "steady_state"
                        and raw.get("steady_state_applied") != 1
                    ):
                        put(
                            key,
                            None,
                            dims=dims,
                            reason="no_steady_window"
                            if raw.get("steady_state_applied") == 0
                            else "collection_failed",
                        )
                    elif (
                        key in ("cached_input_token_rate", "uncached_input_token_rate")
                        and raw.get("cache_usage_coverage") != 1
                    ):
                        put(key, None, dims=dims, reason="insufficient_coverage")
                    else:
                        suffix = (
                            "_full_run"
                            if params.steady_state_only and window == "full_run"
                            else ""
                        )
                        field(
                            key, src + suffix, dims=dims, unit=("token/min", "token/s")
                        )
        if params.judge_enable and params.judge_sample_rate > 0:
            for key in (
                "judge_good_acc_rate",
                "judge_poor_rate",
                "judge_halluc_clear_rate",
            ):
                field(
                    key,
                    key,
                    reason="no_samples"
                    if raw.get("judge_kept_count") == 0
                    else "collection_failed",
                )

    point = Point(
        id=1,
        axes=axes,
        phase="measure",
        status="failed" if result.error else "completed",
        readings=readings,
        **({"reason": "module_error"} if result.error else {}),
    )
    return ModuleMeasurement(version=1, points=[point])
