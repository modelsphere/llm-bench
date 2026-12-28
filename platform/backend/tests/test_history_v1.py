"""Exercise the frozen migration without importing today's caps or registry."""

from pathlib import Path
from runpy import run_path

import pytest

codec = run_path(str(Path(__file__).parents[1] / "alembic/versions/010_history_v1.py"))


@pytest.mark.parametrize(
    "extra,applied,expected",
    [
        ({}, None, 2),
        ({"concurrency_override": 9}, 6, 6),
        ({"concurrency_override": 9}, None, None),
        ({"module_concurrency_overrides": {"bfcl_v4": 5}}, None, None),
        ({"module_concurrency_overrides": {"replay": 5}}, None, 2),
    ],
)
def test_migrate_fixed_concurrency(extra, applied, expected):
    row = {
        "params_json": {"concurrency": 2},
        "module_name": "bfcl_v4",
        "applied_concurrency": applied,
        "extra_params": extra,
    }
    params = codec["historical_params"](row)
    data = codec["convert_history"]("bfcl_v4", {"accuracy": 0.9}, params)
    assert data["points"][0]["concurrency"] == expected
    assert row["params_json"] == {"concurrency": 2}
    grid = codec["convert_history"]("bfcl_v4", {"c4.accuracy": 0.8}, params)
    assert grid["points"][0]["concurrency"] == 4


def test_timed_and_auto_do_not_claim_a_fixed_level():
    row = {
        "params_json": {"schedule": "timed", "concurrency": 8},
        "module_name": "replay",
        "applied_concurrency": 6,
        "extra_params": {},
    }
    params = codec["historical_params"](row)
    replay = codec["convert_history"]("replay", {"equivalent_tpm": 120}, params)
    assert replay["points"][0]["concurrency"] is None
    auto = codec["convert_history"](
        "perf_guidellm_sweep",
        {"output_tps_mean": 5, "reported_concurrency": 2},
        {"concurrency": 2, "search_mode": "auto"},
    )
    assert auto["points"][0]["concurrency"] is None
    assert auto["confirmation"] == "unknown"
