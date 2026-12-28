"""Same tests run against the LLMBench source and the wheel shipped with Core."""

from copy import deepcopy

import pytest
from llm_metric_schema import MetricCatalog, ModuleMeasurement, registry


def catalog():
    return MetricCatalog.model_validate(
        {
            "definitions": [registry()["ttft"], registry()["success_rate"]],
            "instances": [
                {
                    "instance": "test",
                    "module_name": "test",
                    "axes": {"concurrency": "integer"},
                    "capabilities": [
                        {"id": "ttft", "statistics": ["p99"]},
                        {"id": "success_rate"},
                    ],
                }
            ],
        }
    )


POINT = {
    "id": 1,
    "axes": {"concurrency": 4},
    "status": "completed",
    "readings": [
        {"id": "ttft", "stat": "p99", "value": None, "reason": "no_samples"},
        {"id": "success_rate", "value": 0},
    ],
}


def check(*points):
    m = ModuleMeasurement(version=1, points=list(points))
    m.validate_for(catalog(), "test")
    return m


def test_repeat_and_partial():
    error = dict(POINT, id=2, status="failed", reason="timeout", readings=[])
    doc = check(POINT, error, dict(POINT, id=4)).payload()
    assert doc["points"][0] == POINT
    assert ModuleMeasurement.model_validate(doc).points[-1].phase == "measure"


@pytest.mark.parametrize(
    "change",
    [
        {"samples": 0},
        {"reason": None},
        {"reason": "unsupported"},
        {"reason": "not_requested"},
        {"value": 0},
        {"stat": "p50"},
        {"id": "unknown"},
        {"dimensions": {"input_length_bucket": "foo"}},
    ],
)
def test_bad_reading(change):
    data = deepcopy(POINT)
    data["readings"][0].update(change)
    with pytest.raises(ValueError):
        check(data)


@pytest.mark.parametrize(
    "change",
    [
        {"axes": {}},
        {"axes": {"concurrency": True}},
        {"axes": {"concurrency": 0}},
        {"readings": []},
        {"reason": "error"},
        {"readings": POINT["readings"] * 2},
        {"round": 1},
        {"status": "failed"},
    ],
)
def test_bad_point(change):
    with pytest.raises(ValueError):
        check({**POINT, **change})


@pytest.mark.parametrize(
    "change",
    [
        {"attempt": 1},
        {"score": 0},
        {"version": True},
        {"version": 2},
        {"points": []},
        {"points": [POINT, POINT]},
        {"extension": {}},
    ],
)
def test_bad_envelope(change):
    with pytest.raises(ValueError):
        ModuleMeasurement.model_validate({"version": 1, "points": [POINT], **change})


def test_single_point_contract_uses_the_declared_axes():
    measured = check(POINT)
    measured.validate_single(catalog(), "test", {"concurrency": 4}, completed=True)
    with pytest.raises(ValueError, match="axes"):
        measured.validate_single(
            catalog(), "test", {"concurrency": 4.0}, completed=True
        )
    with pytest.raises(ValueError, match="status"):
        measured.validate_single(catalog(), "test", {"concurrency": 4}, completed=False)


@pytest.mark.parametrize(
    "plan",
    [
        {},
        {"axes": None, "grid": {"axis": "concurrency", "levels": [1, 2]}},
        {"auto_max_concurrency": True},
        {"grid": {"axis": "concurrency", "levels": [2, 1]}},
        {"grid": {"axis": "concurrency", "levels": [1, 1]}},
        {"grid": {"axis": "concurrency", "levels": [1, False]}},
        {"grid": None},
        {"axes": {}, "auto_max_concurrency": 1},
    ],
)
def test_invalid_point_plan(plan):
    from llm_metric_schema import RunBinding

    with pytest.raises(ValueError):
        RunBinding(run_id=12, **plan)


@pytest.mark.parametrize("levels", [[2], [1, 4], [1, 1], [1, 2, 4, 8]])
def test_grid_requires_frozen_prefix(levels):
    from llm_metric_schema import RunBinding

    grid = RunBinding(run_id=12, grid={"axis": "concurrency", "levels": [1, 2, 4]})
    data = {
        "version": 1,
        "points": [
            dict(POINT, id=i, axes={"concurrency": c}) for i, c in enumerate(levels, 1)
        ],
    }
    doc = catalog()
    with pytest.raises(ValueError, match="grid"):
        grid.read(data, doc, doc.instances[0], completed=True)
