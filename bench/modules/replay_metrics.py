"""The read-only Replay pilot. Keep declarations outside the pinned execution source."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from llm_metric_schema import ModuleMetrics

from bench.tests.functional.replay import TTFT_INPUT_BUCKETS


def describe_replay(params) -> ModuleMetrics:
    from llm_metric_schema import MetricCapability, ModuleMetrics

    timed = params.schedule == "timed"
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
            dimensions={"input_length_bucket": [b[0] for b in TTFT_INPUT_BUCKETS]},
            description="Successful requests with known positive prompt token counts.",
        ),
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
        MetricCapability(
            id="e2e_latency",
            statistics=["mean", "p50", "p90", "p99"] if timed else ["p50", "p99"],
            description="From scheduled send, including lag."
            if timed
            else "From request start, including retries.",
        ),
    ]
    if timed:
        metrics.extend(
            [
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
    return ModuleMetrics(capabilities=metrics)
