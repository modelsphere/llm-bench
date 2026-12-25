"""Shared definitions. Computation stays in the producing module."""

from .types import MetricDefinition


def _rate(key: str, label: str, description: str, **options) -> MetricDefinition:
    return MetricDefinition(
        id=key,
        name=label,
        description=description,
        category="throughput",
        type="float",
        unit="token/s",
        min=0,
        direction="higher",
        **options,
    )


def _ratio(
    key: str, label: str, description: str, category: str, direction: str
) -> MetricDefinition:
    return MetricDefinition(
        id=key,
        name=label,
        description=description,
        category=category,
        type="float",
        unit="ratio",
        min=0,
        max=1,
        direction=direction,
    )


LATENCIES = ["mean", "p50", "p90", "p99"]
SPEEDS = ["mean", "p10", "p50", "p90"]

PUBLIC = (
    MetricDefinition(
        id="accuracy",
        category="quality",
        name="Accuracy",
        type="float",
        unit="ratio",
        description="Correct cases divided by all evaluated cases in the declared population.",
        min=0,
        max=1,
        direction="higher",
        dimensions={"task": "string"},
    ),
    _rate(
        "total_token_rate",
        "Total throughput",
        "Prompt and output tokens per second of the deployment measurement window.",
        dimensions={"window": "string"},
    ),
    _rate(
        "output_token_rate_per_slot",
        "Output throughput per concurrency slot",
        "Aggregate output throughput divided by the configured concurrency of this point.",
    ),
    MetricDefinition(
        id="ttft",
        category="latency",
        name="Time to first token",
        description="Time until the first generated token, including reasoning.",
        type="float",
        unit="ms",
        min=0,
        direction="lower",
        statistics=LATENCIES,
        dimensions={"input_length_bucket": "string"},
    ),
    MetricDefinition(
        id="e2e_latency",
        category="latency",
        name="Request latency",
        description="Elapsed time to request completion from the declared start.",
        type="float",
        unit="ms",
        min=0,
        direction="lower",
        statistics=LATENCIES,
    ),
    MetricDefinition(
        id="schedule_lag",
        category="latency",
        name="Schedule lag",
        description="Delay of the actual request start after its scheduled send time.",
        type="float",
        unit="ms",
        min=0,
        direction="lower",
        statistics=["p99"],
    ),
    _rate(
        "input_token_rate",
        "Input throughput",
        "Prompt tokens including cache hits per second of the deployment measurement window.",
        dimensions={"window": "string"},
    ),
    _rate(
        "output_token_rate",
        "Output throughput",
        "Generated tokens per second of the deployment measurement window.",
        dimensions={"window": "string"},
    ),
    _rate(
        "cached_input_token_rate",
        "Cached input throughput",
        "Cache-hit input tokens per second of deployment time.",
        dimensions={"window": "string"},
    ),
    _rate(
        "uncached_input_token_rate",
        "Uncached input throughput",
        "Uncached input tokens per second of deployment time.",
        dimensions={"window": "string"},
    ),
    _rate(
        "equivalent_token_rate",
        "Equivalent throughput",
        "Estimated overall token rate weighted by the production concurrency distribution.",
    ),
    _rate(
        "request_output_token_rate",
        "Per-request output speed",
        "Generated tokens divided by end-to-end time for each request, including prefill.",
        statistics=SPEEDS,
    ),
    _rate(
        "request_prefill_token_rate",
        "Per-request prefill speed",
        "Prompt tokens divided by time to first token for each request.",
        statistics=SPEEDS,
    ),
    _ratio(
        "success_rate",
        "Request success rate",
        "Successful requests as a fraction of attempted logical requests.",
        "reliability",
        "higher",
    ),
    _ratio(
        "cache_hit_rate",
        "Cache hit rate",
        "Fraction of prompt tokens served from cache for requests with paired usage.",
        "efficiency",
        "higher",
    ),
    _ratio(
        "judge_good_acc_rate",
        "Good or acceptable answers",
        "Good or acceptable answers and tool calls divided by kept samples.",
        "quality",
        "higher",
    ),
    _ratio(
        "judge_poor_rate",
        "Poor answers",
        "Poor answers divided by kept samples.",
        "quality",
        "lower",
    ),
    _ratio(
        "judge_halluc_clear_rate",
        "Clear hallucinations",
        "Clear hallucinations divided by kept samples.",
        "quality",
        "lower",
    ),
)


def registry(extra: tuple[MetricDefinition, ...] = ()) -> dict[str, MetricDefinition]:
    """Local extensions may add new definitions but cannot replace existing ones."""
    result = {}
    for definition in (*PUBLIC, *extra):
        if definition.id in result:
            raise ValueError(f"duplicate metric ID: {definition.id}")
        result[definition.id] = definition.model_copy(deep=True)
    return result
