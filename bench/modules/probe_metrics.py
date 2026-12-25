"""Results from replaying a fixed request. Each probe has a distinct population."""

from bench.modules.point_metrics import (
    capabilities,
    checked_count,
    checked_rate,
    count,
    ratio,
    reading,
    single_point,
)

_COMMON = {
    "total_requests": "Scheduled requests",
    "completed_requests": "Requests with a completed HTTP response",
    "error_requests": "Requests that failed during transport or response handling",
}
_JUDGE = {
    **_COMMON,
    "judged_requests": "Responses with a verdict accepted by the probe parser",
    "judge_error_count": "Judge errors or unparseable verdicts",
    "hallucination_count": "Judged responses marked as hallucinations",
    "empty_response_count": "Completed responses with no answer to judge",
    "reasoning_only_count": "Completed responses with reasoning but no final text",
}
_TOOLS = {
    **_COMMON,
    "valid_tool_call_count": "Responses in which all returned tool calls passed validation",
    "invalid_tool_call_count": "Responses with at least one invalid call",
    "no_tool_call_count": "Completed responses without a call",
    "truncated_requests": "Completed responses ending at the length limit, regardless of call validity",
}


def _counts(module, labels):
    return tuple(
        count(f"{module}.{key}", key.replace("_", " ").capitalize(), label)
        for key, label in labels.items()
    )


JUDGE_DEFINITIONS = (
    *_counts("hallucination", _JUDGE),
    ratio(
        "hallucination.hallucination_rate",
        "Hallucination rate",
        "Hallucinations divided by verdicts accepted by the native probe parser. "
        "Excludes unjudged responses.",
        lower=True,
        category="quality",
    ),
)
TOOL_DEFINITIONS = (
    *_counts("tool_call_success", _TOOLS),
    ratio(
        "tool_call_success.valid_response_rate",
        "Valid tool-call response rate",
        "Responses with one or more calls, all valid, divided by all requests including errors. "
        "Names must be nonempty and match the declared list when present. Nonblank "
        "arguments must parse as JSON. No schema validation or execution.",
        category="quality",
    ),
    ratio(
        "tool_call_success.error_rate",
        "Request error rate",
        "Request errors divided by all requests.",
        lower=True,
    ),
)


def describe_judge(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"concurrency": "integer"}, capabilities=capabilities(JUDGE_DEFINITIONS)
    )


def describe_tools(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"concurrency": "integer"}, capabilities=capabilities(TOOL_DEFINITIONS)
    )


def _observations(module, params, result, labels):
    counts = {key: checked_count(result.metrics, key) for key in labels}
    total = counts["total_requests"]
    finished = counts["completed_requests"] + counts["error_requests"]
    if total != params.num_requests or finished > total:
        raise ValueError("inconsistent probe request counts")
    if finished < total:
        result.error = "Probe did not finish all scheduled requests"
    return counts, [reading(f"{module}.{key}", n) for key, n in counts.items()]


def measure_judge(params, result):
    if result.error and not result.metrics:
        return None
    counts, readings = _observations("hallucination", params, result, _JUDGE)
    judged = counts["judged_requests"]
    completed = counts["completed_requests"]
    missed = counts["judge_error_count"] + counts["empty_response_count"]
    if (
        judged + missed != completed
        or counts["hallucination_count"] > judged
        or counts["reasoning_only_count"] > completed
    ):
        raise ValueError("inconsistent judge population")
    # The native report uses zero hallucinations and a perfect complement for
    # an empty denominator. Neither value is evidence of model quality.
    missing = None
    if result.error:
        missing = "insufficient_coverage"
    elif not judged:
        missing = "collection_failed" if counts["judge_error_count"] else "no_samples"
    readings.append(
        reading(
            "hallucination.hallucination_rate",
            checked_rate(
                result.metrics,
                "hallucination_rate",
                counts["hallucination_count"],
                judged,
            ),
            missing=missing,
        )
    )
    return single_point(
        {"concurrency": params.concurrency},
        readings,
        failure="interrupted" if result.error else None,
    )


def measure_tools(params, result):
    if result.error and not result.metrics:
        return None
    counts, readings = _observations("tool_call_success", params, result, _TOOLS)
    completed = counts["completed_requests"]
    with_tool = counts["valid_tool_call_count"] + counts["invalid_tool_call_count"]
    if (
        with_tool != checked_count(result.metrics, "tool_call_count")
        or with_tool + counts["no_tool_call_count"] != completed
        or counts["truncated_requests"] > completed
    ):
        raise ValueError("inconsistent tool-call population")
    missing = "insufficient_coverage" if result.error else None
    for key, source, numerator in (
        ("valid_response_rate", "tool_call_success_rate", "valid_tool_call_count"),
        ("error_rate", "error_rate", "error_requests"),
    ):
        readings.append(
            reading(
                f"tool_call_success.{key}",
                checked_rate(
                    result.metrics, source, counts[numerator], counts["total_requests"]
                ),
                missing=missing,
            )
        )
    return single_point(
        {"concurrency": params.concurrency},
        readings,
        failure="interrupted" if result.error else None,
    )
