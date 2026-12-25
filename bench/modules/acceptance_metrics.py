"""Functional acceptance: only executed checks contribute to pass rate."""

from bench.modules.point_metrics import (
    capabilities,
    checked_count,
    checked_rate,
    count,
    ratio,
    reading,
    single_point,
)
from bench.tests.functional.functional_acceptance import TEST_CATALOG

_COUNTS = {
    "tests_total": "Checks recorded, including skips",
    "tests_executed": "Checks with a pass or fail decision",
    "tests_passed": "Checks that passed",
    "tests_failed": "Checks that failed",
    "tests_skipped": "Configured or runtime skips",
}
_VISION = {"d05_multimodal", "d08_image_url_blocked", "t13_multimodal_base64"}
_FLAG = "functional_acceptance.check_passed"
_SUMMARY = (
    *(
        count(f"functional_acceptance.{key}", key.replace("_", " ").capitalize(), label)
        for key, label in _COUNTS.items()
    ),
    ratio(
        "functional_acceptance.pass_rate",
        "Check pass rate",
        "Passed checks divided by executed checks, excluding skips.",
        category="quality",
    ),
)
DEFINITIONS = (
    *_SUMMARY,
    dict(
        id=_FLAG,
        name="Check passed",
        description="Boolean verdict for one executed check.",
        category="quality",
        type="boolean",
        unit="bool",
        direction=None,
        dimensions={"check": "string"},
    ),
)


def _enabled(params):
    disabled = set(params.skip_tests)
    if params.multimodal == "off":
        disabled.update(_VISION)
    return [
        key
        for key, _ in TEST_CATALOG
        if key not in disabled
        and (params.run_dimensions if key.startswith("d") else params.run_extended)
    ]


def describe(params):
    from llm_metric_schema import ModuleMetrics

    rows = capabilities(_SUMMARY)
    checks = _enabled(params)
    if checks:
        rows.append(dict(id=_FLAG, dimensions={"check": checks}))
    return ModuleMetrics(axes={}, capabilities=rows)


def measure(params, result):
    if result.error and not result.metrics:
        return None
    raw = result.metrics
    counts = {key: checked_count(raw, key) for key in _COUNTS}
    executed = counts["tests_executed"]
    skipped = set(raw["skipped_checks"])
    checks = _enabled(params)
    recorded = {key for key, _ in TEST_CATALOG if key in raw}
    if (
        executed != counts["tests_passed"] + counts["tests_failed"]
        or counts["tests_total"] != executed + counts["tests_skipped"]
        or len(skipped) != counts["tests_skipped"]
        or not skipped <= {k for k, _ in TEST_CATALOG}
        or recorded.intersection(skipped)
        or not recorded.issubset(checks)
        or any(
            type(raw[k]) not in (int, float) or raw[k] not in (0, 1) for k in recorded
        )
        or len(recorded) != executed
        or sum(raw[k] for k in recorded) != counts["tests_passed"]
    ):
        raise ValueError("inconsistent acceptance check outcomes")
    readings = [reading(f"functional_acceptance.{key}", n) for key, n in counts.items()]
    absent = set(checks) - recorded - skipped
    missing = (
        "insufficient_coverage" if absent else "no_samples" if not executed else None
    )
    readings.append(
        reading(
            "functional_acceptance.pass_rate",
            checked_rate(raw, "pass_rate", counts["tests_passed"], executed),
            missing=missing,
        )
    )
    for key in checks:
        readings.append(
            reading(
                _FLAG,
                bool(raw[key]) if key in recorded else None,
                dimensions={"check": key},
                missing="no_samples" if key in skipped else None,
            )
        )
    return single_point({}, readings)
