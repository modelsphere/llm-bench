"""Add the native passed-case rate without changing the shared scan producer."""

from pathlib import Path

from bench.modules import scan_metrics

RATE = "bfcl.passed_cases_per_hour"
DEFINITIONS = (*scan_metrics.BFCL_DEFINITIONS, {
    "id": RATE,
    "category": "throughput",
    "name": "BFCL passed cases per hour",
    "description": "Officially passed cases per generation wall hour, excluding grading.",
    "type": "float",
    "unit": "cases/h",
    "direction": "higher",
    "min": 0,
})


def describe(params):
    from llm_metric_schema import MetricCapability

    metrics = scan_metrics.describe_bfcl(params)
    metrics.capabilities.append(MetricCapability(id=RATE))
    return metrics


def measure(params, result):
    from llm_metric_schema import Reading

    measured = scan_metrics.measure_bfcl(params, result)
    if measured is None:
        return None
    for point, obs in zip(measured.points, result.observations, strict=True):
        if point.status != "completed":
            continue
        value = obs.metrics.get("passed_cases_per_hour")
        point.readings.append(Reading(
            id=RATE, value=value, **({"reason": "collection_failed"} if value is None else {})
        ))
    return measured


def producer(capabilities):
    # Sealed catalogs fix the exact set of readings and implementation identity.
    if RATE not in capabilities:
        return scan_metrics.measure_bfcl, ()
    return measure, (Path(scan_metrics.__file__),)
