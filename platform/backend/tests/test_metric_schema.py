"""Shared package contract. Also run this file with AutoTune's installed wheel."""

import pytest
from pydantic import ValidationError

from llm_metric_schema import (
    MetricCatalog,
    MetricDefinition,
    MetricRef,
    convert,
    registry,
)


def catalog():
    return {
        "definitions": [registry()["ttft"].model_dump()],
        "instances": [
            {
                "instance": "replay",
                "module_name": "replay",
                "capabilities": [
                    {"id": "ttft", "statistics": ["p50", "p99"]},
                    {
                        "id": "ttft",
                        "statistics": ["p50"],
                        "dimensions": {"input_length_bucket": ["lt_6k"]},
                    },
                ],
            }
        ],
    }


def test_exact_dimensions_and_stats():
    doc = MetricCatalog.model_validate(catalog())
    ref = dict(instance="replay", id="ttft")
    assert doc.resolve(MetricRef(**ref, stat="p99"))
    bucket = {"input_length_bucket": "lt_6k"}
    assert doc.resolve(MetricRef(**ref, stat="p50", dimensions=bucket))
    with pytest.raises(ValueError, match="stat"):
        doc.resolve(MetricRef(**ref, stat="p99", dimensions=bucket))
    with pytest.raises(ValueError, match="dimensions"):
        doc.resolve(MetricRef(**ref, stat="p50", dimensions={"task": "lt_6k"}))
    with pytest.raises(ValueError, match="instance"):
        doc.resolve(MetricRef(instance="replay#2", id="ttft", stat="p99"))
    assert (
        MetricCatalog.model_validate_json(doc.model_dump_json()).digest()
        == doc.digest()
    )


@pytest.mark.parametrize(
    "row",
    [
        {"id": "unknown"},
        {"id": "ttft"},
        {"id": "ttft", "statistics": ["p95"]},
        {"id": "ttft", "statistics": ["p99"]},  # overlaps
        {"id": "ttft", "statistics": ["mean"], "dimensions": {"task": [1]}},
        {
            "id": "ttft",
            "statistics": ["mean"],
            "dimensions": {"input_length_bucket": [1]},
        },
        {"id": "ttft", "statistics": ["mean"], "unit": "s"},
    ],
)
def test_invalid_declarations(row):
    doc = catalog()
    doc["instances"][0]["capabilities"].append(row)
    with pytest.raises(ValidationError):
        MetricCatalog.model_validate(doc)


def test_extensions_and_duplicates():
    extra = MetricDefinition(
        id="example.recall",
        name="Recall",
        category="quality",
        direction="higher",
        unit="ratio",
        type="float",
        dimensions={"k": "integer"},
        description="Recall at K.",
    )
    assert registry((extra,))[extra.id] == extra
    with pytest.raises(ValueError, match="duplicate"):
        registry((registry()["ttft"],))
    doc = catalog()
    doc["definitions"] *= 2
    with pytest.raises(ValidationError, match="duplicate"):
        MetricCatalog.model_validate(doc)


def test_units_and_boundaries():
    assert convert(4800, "token/min", "token/s") == 80
    assert convert(1.5, "s", "ms") == 1500
    assert convert(1, "percent", "ratio") == 0.01
    assert convert(12.5, "cases/h", "cases/h") == 12.5
    assert convert(1.82, "MPix/s", "MPix/s") == 1.82
    with pytest.raises(ValueError):
        convert(1, "MPix/s", "token/s")
    with pytest.raises(ValueError):
        convert(1, "cases/h", "request/s")
    with pytest.raises(ValueError):
        convert(1, "token/s", "token/s/GPU")
    ratio = registry()["success_rate"]
    for v in (0, 0.1, 1):
        ratio.validate_value(v)
    for v in (False, float("inf"), float("nan"), "1", -1, 1.01):
        with pytest.raises(ValueError):
            ratio.validate_value(v)
