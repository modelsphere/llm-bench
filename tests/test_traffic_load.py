"""scripts/traffic_load.py: slowdown estimates on requests whose true slowdown
is known and whose mix shifts with load."""
from __future__ import annotations

import importlib.util
import json
import math
import random
import sys
from pathlib import Path

_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(_DIR))
_spec = importlib.util.spec_from_file_location("traffic_load", _DIR / "traffic_load.py")
tl = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tl)

TRUE_S = {1: 1.0, 2: 1.05, 3: 1.2, 4: 1.6}


def _reqs(n_per_group=2000, seed=1):
    """Busier groups carry longer outputs and prompts: raw latency overstates
    their slowdown."""
    rng = random.Random(seed)
    out = []
    for g, s in TRUE_S.items():
        for _ in range(n_per_group):
            o = rng.lognormvariate(math.log(150 * (1 + 0.5 * (g - 1))), 0.8)
            u = rng.lognormvariate(math.log(800 * g), 0.7)
            k = rng.uniform(0, 4) * u
            size = 0.3 + 0.2 * u / 1000 + 0.02 * k / 1000 + 4.0 * o / 1000
            out.append({"g": g, "c": g, "start": 0.0, "r": s * size * rng.lognormvariate(0, 0.1),
                        "u": u, "k": k, "o": round(o) + 1, "ttft": None, "last": None})
    return out


def test_regression_recovers_the_slowdown_despite_the_mix():
    reqs = _reqs()
    groups = sorted(TRUE_S)
    reg = tl.fit_regression(reqs, groups)
    for g, s in TRUE_S.items():
        assert abs(reg["slowdown"][g] / s - 1) < 0.03, (g, reg["slowdown"][g])
    assert abs(reg["size_coefficients_s"]["per_1k_output"] - 4.0) < 0.3
    raw = tl.slowdown_raw(reqs, groups)
    assert raw[4] > TRUE_S[4] * 1.4          # raw latency mistakes size for waiting


def test_bands_and_per_token_are_closer_than_raw():
    reqs = _reqs()
    groups = sorted(TRUE_S)
    raw, bands, tok = (f(reqs, groups) for f in (tl.slowdown_raw, tl.slowdown_bands, tl.slowdown_per_token))
    assert abs(bands[4] - 1.6) < abs(raw[4] - 1.6)
    assert abs(tok[4] - 1.6) < abs(raw[4] - 1.6)


def test_classify():
    share = {1: 1.0, 2: 0.6, 3: 0.3, 4: 0.05}
    es = tl.elasticities({1: 1.0, 2: 1.02, 3: 1.05, 4: 1.6}, {1: 1, 2: 2, 3: 3, 4: 4})
    v = tl.classify(es, share)
    assert v["knee_group"] == 4 and v["category"] == "idle"
    es = tl.elasticities({1: 1.0, 2: 1.05, 3: 1.5, 4: 2.5}, {1: 1, 2: 2, 3: 3, 4: 4})
    assert tl.classify(es, share)["category"] == "moderate"
    es = tl.elasticities({1: 1.0, 2: 1.8, 3: 2.7, 4: 3.6}, {1: 1, 2: 2, 3: 3, 4: 4})
    assert tl.classify(es, share)["category"] == "busy"
    es = tl.elasticities({1: 1.0, 2: 1.01, 3: 1.02, 4: 1.03}, {1: 1, 2: 2, 3: 3, 4: 4})
    assert tl.classify(es, share) == {"knee_group": None, "w_log": 0.0, "category": "idle", "crossings": 0}


def test_chunk_times_as_timestamps_or_offsets():
    assert tl._chunk_offset(1_700_000_000.5, 1_700_000_000.0, 3.0) == 0.5
    assert math.isclose(tl._chunk_offset(1_700_000_000_500, 1_700_000_000.0, 3.0), 0.5)
    assert tl._chunk_offset(0.5, 1_700_000_000.0, 3.0) == 0.5
    assert tl._chunk_offset(500, 1_700_000_000.0, 3.0) == 0.5
    assert math.isclose(tl._chunk_offset(50, 1_700_000_000.0, 3.0), 0.05)    # ms
    assert tl._chunk_offset(1_700_000_010.0, 1_700_000_000.0, 3.0) is None   # after the end


def test_main_on_a_file(tmp_path):
    rng = random.Random(3)
    rows, t = [], 1_700_000_000.0
    for i in range(3000):
        t += rng.expovariate(1.5)
        o = rng.randint(20, 400)
        rt = 0.3 + 0.004 * o
        rows.append({"ts": t, "rt": rt, "prompt_tokens": 1000, "completion_tokens": o,
                     tl.CACHED: 800, "first_chunk_t": t + 0.2, "last_chunk_t": t + rt})
    p = tmp_path / "rows.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows))
    r = tl.main(["--file", str(p), "--min-group", "100", "--out", str(tmp_path / "o.json")])
    assert r["requests"] == 3000 and len(r["groups"]) >= 2
    # No contention was simulated: every method should call it idle.
    assert all(v["category"] == "idle" for v in r["verdict"].values()), r["verdict"]
