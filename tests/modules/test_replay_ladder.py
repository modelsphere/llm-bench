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


def test_plan_is_warmup_then_one_sample():
    plan = ladder.plan_slices(1000, per_level=100, warmup=100)
    assert plan["warmup"] == (0, 100)
    assert plan["sample"] == (100, 200)
    assert plan["used"] == 200


def test_plan_refuses_a_short_dataset():
    with pytest.raises(ValueError, match="needs 250 records"):
        ladder.plan_slices(200, per_level=150, warmup=100)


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


def _row(dispatch, done, out=10, ok=True):
    return {"t_dispatch": dispatch, "t_done": done, "success": ok, "ttft_ms": 100,
            "total_ms": (done - dispatch) * 1000, "prompt_tokens": 100,
            "completion_tokens": out, "cached_tokens": 50}


def test_level_stats_whole_and_busy():
    # C=2, four requests: two dispatched at 0, two at 1 (the last dispatch);
    # only the first two finish while both workers are busy.
    rows = [_row(0, 1), _row(0, 1), _row(1, 3, out=21), _row(1, 4, out=21)]
    s = ladder.level_stats(2, rows, last_dispatch=1.0)
    assert s["wall_s"] == 4.0
    assert s["requests_per_s"] == 1.0                     # 4 / 4 s
    assert s["output_tpm"] == 62 * 60 / 4
    assert s["busy_s"] == 1.0 and s["busy_completions"] == 2
    assert s["busy_requests_per_s"] == 2.0                # 2 / 1 s
    assert s["cached_share"] == 0.5
    assert s["requests"] == 4 and s["failed"] == 0
    assert math.isclose(s["in_flight_mean"], (1 + 1 + 2 + 3) / 4)
    # Latency covers the whole sample: every level measures the same requests.
    assert s["e2e_p50_ms"] == 1500


def test_level_stats_no_busy_part_when_the_sample_fits_in_c():
    rows = [_row(0, 1), _row(0, 2)]
    s = ladder.level_stats(4, rows, last_dispatch=0.0)
    assert s["busy_requests_per_s"] is None and s["requests_per_s"] == 1.0


def test_whole_level_units_give_the_same_e():
    # The same sample at every level: requests, output and total tokens per
    # second are the same work over the same wall clock.
    a = ladder.level_stats(1, [_row(0, 2), _row(2, 4)], 2.0)
    b = ladder.level_stats(2, [_row(0, 3), _row(0, 3)], 0.0)
    es = {k: ladder.elasticities([a, b], k)[0]["e"] for k in ("requests_per_s", "output_tpm", "total_tpm")}
    assert math.isclose(es["requests_per_s"], es["output_tpm"]) and math.isclose(es["output_tpm"], es["total_tpm"])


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
    ds = _dataset(tmp_path, 20)
    out = tmp_path / "ladder.json"
    r = ladder.main(["--api-url", f"{MOCK_URL}/v1", "--model", MOCK_MODEL, "--dataset", str(ds),
                     "--levels", "1,2,4", "--requests-per-level", "6", "--warmup-requests", "4",
                     "--repeat", "2", "--no-flush", "--out", str(out)])
    assert [s["concurrency"] for s in r["levels"]] == [1, 2, 4]
    assert [s["requests"] for s in r["levels"]] == [6, 6, 6]
    assert all(s["failed"] == 0 and s["wall_s"] > 0 for s in r["levels"])
    assert len(r["e"]["requests_per_s"]) == 2
    assert r["repeat"][0]["concurrency"] == 2
    assert json.loads(out.read_text())["records"] == 20
