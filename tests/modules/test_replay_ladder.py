"""scripts/replay_ladder.py: the plan, the knee arithmetic, and one small
ladder against the mock server."""
from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path

import pytest

from tests.modules.conftest import MOCK_MODEL, MOCK_URL

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "replay_ladder.py"
_spec = importlib.util.spec_from_file_location("replay_ladder", _PATH)
ladder = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(ladder)


def test_plan_is_contiguous_after_warmup():
    plan = ladder.plan_slices(1000, [1, 2, 4], per_c=20, warmup=100)
    assert plan["warmup"] == (0, 100)
    assert plan["levels"] == {1: (100, 120), 2: (120, 160), 4: (160, 240)}
    assert plan["used"] == 240


def test_plan_refuses_a_short_dataset():
    with pytest.raises(ValueError, match="needs 2640 records"):
        ladder.plan_slices(2000, [1, 2, 4, 8, 16, 32, 64], per_c=20, warmup=100)


def test_levels_must_ascend():
    assert ladder.parse_levels("1,2,4") == [1, 2, 4]
    with pytest.raises(ValueError):
        ladder.parse_levels("4,2")


def _curve(cs, x_max=380.0, half=6.0):
    """Throughput X(C) = X_max · C / (C + half): e = half / (C + half), so the
    knee (e = 0.5) is at C = half."""
    return [{"concurrency": c, "total_tpm": x_max * c / (c + half),
             "e2e_mean_ms": 900.0 * (c + half) / half} for c in cs]


def test_knee_of_a_saturating_curve():
    levels = _curve([1, 2, 4, 8, 16, 32])
    es = ladder.elasticities(levels, "total_tpm")
    k = ladder.knee(es)
    assert k["crossings"] == 1
    assert k["c_full_rounded"] == 6
    assert abs(k["c_full"] - 6) < 1.0
    # Kleinrock's power peaks at the same place, within a step.
    assert ladder.power_peak(levels, "total_tpm") in (4, 8)


def test_knee_above_and_below_the_ladder():
    high = ladder.knee(ladder.elasticities(_curve([1, 2, 4], half=100), "total_tpm"))
    assert high["c_full"] is None and "above" in high["reason"]
    low = ladder.knee(ladder.elasticities(_curve([8, 16, 32], half=1), "total_tpm"))
    assert low["c_full"] is None and "below" in low["reason"]


def test_level_stats_leave_out_the_ramp():
    # C=2: four requests; the first two completions are the ramp.
    rows = [
        {"t_dispatch": 0.0, "t_done": 1.0, "success": True, "ttft_ms": 900, "total_ms": 1000,
         "prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 50},
        {"t_dispatch": 0.0, "t_done": 1.0, "success": True, "ttft_ms": 900, "total_ms": 1000,
         "prompt_tokens": 100, "completion_tokens": 10, "cached_tokens": 50},
        {"t_dispatch": 1.0, "t_done": 3.0, "success": True, "ttft_ms": 100, "total_ms": 2000,
         "prompt_tokens": 100, "completion_tokens": 11, "cached_tokens": 0},
        {"t_dispatch": 1.0, "t_done": 3.0, "success": True, "ttft_ms": 100, "total_ms": 2000,
         "prompt_tokens": 100, "completion_tokens": 11, "cached_tokens": 0},
    ]
    s = ladder.level_stats(2, rows, last_dispatch=1.0)
    assert s["ttft_p50_ms"] == 100          # only the two after the ramp
    assert s["cached_share"] == 0.0
    assert math.isclose(s["tpot_p50_ms"], 190.0)
    assert s["requests"] == 4 and s["failed"] == 0


def _dataset(tmp_path, n):
    body = json.dumps({"model": "m", "messages": [{"role": "user", "content": "hi"}],
                       "max_tokens": 8, "stream": True})
    lines = [json.dumps({"source_file": "t", "line_no": i + 1, "level": "info", "timestamp": "",
                         "request_id": f"r{i}", "channel_id": None, "token_name": None,
                         "request_body": body, "request_json": None, "raw_payload": {}})
             for i in range(n)]
    p = tmp_path / "ds.jsonl"
    p.write_text("\n".join(lines))
    return p


def test_small_ladder_against_the_mock(tmp_path):
    ds = _dataset(tmp_path, 40)
    out = tmp_path / "ladder.json"
    r = ladder.main(["--api-url", f"{MOCK_URL}/v1", "--model", MOCK_MODEL, "--dataset", str(ds),
                     "--levels", "1,2,4", "--requests-per-concurrency", "3", "--warmup-requests", "4",
                     "--repeat", "2", "--flush", "--out", str(out)])
    assert [s["concurrency"] for s in r["levels"]] == [1, 2, 4]
    assert [s["requests"] for s in r["levels"]] == [3, 6, 12]
    assert all(s["failed"] == 0 for s in r["levels"])
    assert len(r["e"]["total_tpm"]) == 2
    assert r["repeat"][0]["concurrency"] == 2
    assert json.loads(out.read_text())["records"] == 40
