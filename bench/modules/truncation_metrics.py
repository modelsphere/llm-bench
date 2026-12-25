"""Long-output measurements distinguish short responses from request failures."""

from bench.modules.point_metrics import (
    capabilities,
    checked_count,
    count,
    ratio,
    reading,
    single_point,
)

DEFINITIONS = (
    count(
        "case_truncation.total_requests",
        "Requested outputs",
        "Number of simultaneous long-output requests in the point.",
    ),
    ratio(
        "case_truncation.error_rate",
        "Request error rate",
        "Requests that raised an error divided by all requests.",
        lower=True,
    ),
    ratio(
        "case_truncation.short_output_rate",
        "Short output rate",
        "Responses below the configured token threshold divided by all requests. "
        "Transport errors never count as short responses.",
        lower=True,
    ),
    ratio(
        "case_truncation.target_met_rate",
        "Length target met",
        "Responses reaching floor(output_tokens × completion_ratio) divided by all "
        "requests. A normal length stop may meet the target.",
        category="quality",
    ),
    dict(
        id="case_truncation.output_tokens",
        name="Output tokens",
        description="Mean final reported completion tokens across error-free responses.",
        type="float",
        unit="token",
        category="workload",
        min=0,
        direction=None,
        statistics=["mean"],
    ),
)


def describe(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"concurrency": "integer"}, capabilities=capabilities(DEFINITIONS)
    )


def measure(params, result):
    raw = result.metrics
    if result.error and not raw:
        return None
    total = checked_count(raw, "total_requests")
    errors = checked_count(raw, "error_requests")
    evidence = raw.get("length_evidence") or {}
    finished = checked_count(evidence, "finished_requests")
    reported = checked_count(evidence, "reported_requests")
    short = checked_count(evidence, "short_requests")
    tokens = checked_count(evidence, "reported_tokens")
    if (
        total != params.concurrency
        or finished > total
        or short > reported
        or reported + errors > finished
    ):
        raise ValueError("inconsistent long-output counts")
    axes = {"concurrency": total}
    if evidence.get("interrupted") or finished < total:
        result.error = "Long-output requests did not finish"
        return single_point(axes, [], failure="interrupted")
    missing = None
    if total == errors:
        missing = "no_samples"
    elif reported != total - errors:
        # A chunk can contain many tokens. Keep the proxy in the legacy report only.
        missing = "insufficient_coverage"
    return single_point(
        axes,
        [
            reading("case_truncation.total_requests", total),
            reading("case_truncation.error_rate", errors / total),
            reading(
                "case_truncation.short_output_rate", short / total, missing=missing
            ),
            reading(
                "case_truncation.target_met_rate",
                (reported - short) / total,
                missing=missing,
            ),
            reading(
                "case_truncation.output_tokens",
                tokens / reported if reported else None,
                stat="mean",
                missing=missing,
            ),
        ],
    )
