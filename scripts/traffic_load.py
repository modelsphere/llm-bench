#!/usr/bin/env python3
"""Is a backend idle, moderately loaded or busy? Read from its gateway logs
alone, before any benchmark.

Production traffic already varies how many requests a backend serves at once.
Group the logged requests by C_req (how many were in flight while each ran,
averaged over its lifetime, see traffic_concurrency.py) and ask how much
slower the same kind of request is in a busier group: the slowdown S(C),
relative to the least loaded group. Between groups

    e = 1 - ln(S2 / S1) / ln(C2 / C1)

is the same elasticity the replay ladder reads from throughput (Little's law:
X = C / R), so the knee is where e falls through 0.5. w_log, the share of
requests sent at or above the knee, sorts the backend:

    idle      w_log < 10 %     latency barely moves with load
    moderate  10 % .. 50 %
    busy      w_log >= 50 %    the typical request already waits

The difficulty is "the same kind of request": busier moments may carry bigger
requests (a long agent session raises the in-flight count by itself), and that
must not read as waiting. So S(C) is estimated five ways, and the mix of each
group is printed next to them, to see which hold up:

    raw        median latency per group, no correction
    per_token  median latency per output token
    bands      median latency within output-length bands, ratios combined
    regress    latency = size(request) × S(group), fitted on every request,
               size = a + b·uncached prompt + c·cached prompt + d·output tokens
    tpot       median time per output token after the first (decode only)

Checks: the curves of the two halves of the window (even and odd days), and
the regression's residuals by time of day (a drift means the size formula
misses something that changes over the day).

Usage:
    python scripts/traffic_load.py --vl-url http://host:9428 --model m \\
        --forwarded-to 10.0.0.1:8050 [--hours 168] [--end 2026-11-04T18:00:00Z] \\
        [--auth-yaml values.yaml] [--out load.json]
    python scripts/traffic_load.py --file rows.jsonl     (rows as VictoriaLogs returns them)
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

sys.path.insert(0, str(Path(__file__).resolve().parent))

from traffic_concurrency import (  # noqa: E402
    VictoriaLogs, _ts, base_query, per_request_concurrency, read_file, vl_headers,
)

METHODS = ("raw", "per_token", "bands", "regress", "tpot")
OUTPUT_BANDS = (0, 64, 256, 1024, float("inf"))
CACHED = "resp_meta.usage.prompt_tokens_details.cached_tokens"
FIELDS = ("_time", "ts", "rt", "first_chunk_t", "last_chunk_t", "prompt_tokens", "completion_tokens",
          CACHED, "resp_meta.usage.reasoning_tokens", "mode")


# --------------------------------------------------------------------------- #
# rows → requests
# --------------------------------------------------------------------------- #


def _num(v: Any) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _chunk_offset(value: Any, start: float, rt: float) -> float | None:
    """Seconds from the start to a chunk time logged either as a timestamp
    (epoch seconds or ms, or ISO) or as an offset (seconds or ms)."""
    v = _ts(value)
    if v is None:
        return None
    if v > 1e11:            # epoch ms
        v = v / 1000 - start
    elif v > 1e8:           # epoch s
        v = v - start
    elif v > rt * 1.5 + 1:  # an offset in ms
        v = v / 1000
    return v if -0.5 <= v <= rt + 0.5 else None


def requests_of(rows: Iterable[dict]) -> tuple[list[dict], int]:
    out, skipped = [], 0
    for row in rows:
        src = row.get("raw_payload") if isinstance(row.get("raw_payload"), dict) else row
        start, rt = _ts(src.get("ts")), _num(src.get("rt"))
        p, o = _num(src.get("prompt_tokens")), _num(src.get("completion_tokens"))
        if start is None or rt is None or rt <= 0 or p is None or o is None:
            skipped += 1
            continue
        k = min(_num(src.get(CACHED)) or 0.0, p)
        first = _chunk_offset(src.get("first_chunk_t"), start, rt)
        last = _chunk_offset(src.get("last_chunk_t"), start, rt)
        out.append({"start": start, "end": start + rt, "r": rt, "u": p - k, "k": k, "o": o,
                    "ttft": first, "last": last})
    return out, skipped


# --------------------------------------------------------------------------- #
# groups and slowdown estimates
# --------------------------------------------------------------------------- #


def assign_groups(reqs: list[dict], min_n: int) -> list[int]:
    """Group label = C_req rounded; the sparse top is folded into the highest
    group with at least `min_n` requests. Returns the labels kept."""
    counts = Counter(max(1, round(q["c"])) for q in reqs)
    kept = [g for g in sorted(counts) if counts[g] >= min_n]
    if not kept:
        return []
    top = kept[-1]
    for q in reqs:
        g = max(1, round(q["c"]))
        q["g"] = g if g in kept else (top if g > top else None)
    return kept


def _median(vals: list[float]) -> float | None:
    return statistics.median(vals) if vals else None


def _rel(by_group: dict[int, float | None], groups: list[int]) -> dict[int, float | None]:
    ref = by_group.get(groups[0])
    return {g: (by_group[g] / ref if by_group.get(g) and ref else None) for g in groups}


def slowdown_raw(reqs, groups):
    return _rel({g: _median([q["r"] for q in reqs if q.get("g") == g]) for g in groups}, groups)


def slowdown_per_token(reqs, groups, min_out=16):
    return _rel({g: _median([q["r"] / q["o"] for q in reqs if q.get("g") == g and q["o"] >= min_out])
                 for g in groups}, groups)


def tpot_of(q: dict) -> float | None:
    if q["ttft"] is None or q["o"] < 16:
        return None
    end = q["last"] if q["last"] is not None else q["r"]
    return (end - q["ttft"]) / (q["o"] - 1) if end > q["ttft"] else None


def slowdown_tpot(reqs, groups):
    return _rel({g: _median([t for q in reqs if q.get("g") == g and (t := tpot_of(q)) is not None])
                 for g in groups}, groups)


def slowdown_bands(reqs, groups, min_cell=20):
    """Within each output-length band, median latency of a group ÷ that of the
    reference group; bands combined as a weighted geometric mean."""
    cells: dict[tuple[int, int], list[float]] = defaultdict(list)
    for q in reqs:
        if q.get("g") is None:
            continue
        b = next(i for i in range(len(OUTPUT_BANDS) - 1) if q["o"] < OUTPUT_BANDS[i + 1])
        cells[(b, q["g"])].append(q["r"])
    out: dict[int, float | None] = {}
    for g in groups:
        num = den = 0.0
        for b in range(len(OUTPUT_BANDS) - 1):
            ref, cur = cells.get((b, groups[0]), []), cells.get((b, g), [])
            if len(ref) >= min_cell and len(cur) >= min_cell:
                w = min(len(ref), len(cur))
                num += w * math.log(statistics.median(cur) / statistics.median(ref))
                den += w
        out[g] = math.exp(num / den) if den else None
    return out


def _solve(a: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    m = [row[:] + [b[i]] for i, row in enumerate(a)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(m[r][i]))
        m[i], m[p] = m[p], m[i]
        if abs(m[i][i]) < 1e-12:
            raise ValueError("singular")
        for r in range(n):
            if r != i:
                f = m[r][i] / m[i][i]
                m[r] = [x - f * y for x, y in zip(m[r], m[i])]
    return [m[i][n] / m[i][i] for i in range(n)]


def _x(q: dict) -> list[float]:
    return [1.0, q["u"] / 1000, q["k"] / 1000, q["o"] / 1000]


def fit_regression(reqs, groups, iters: int = 40) -> dict[str, Any]:
    """latency ≈ S(group) × (a + b·u + c·k + d·o), relative error minimised:
    alternately a least-squares fit of the size coefficients with S fixed
    (each request's error taken relative to its own latency), and S per group
    as the median of latency ÷ size with the coefficients fixed."""
    data = [q for q in reqs if q.get("g") is not None]
    s = {g: 1.0 for g in groups}
    beta = [1.0, 0.0, 0.0, 0.01]
    for _ in range(iters):
        ata = [[0.0] * 4 for _ in range(4)]
        atb = [0.0] * 4
        for q in data:
            z = [s[q["g"]] * x / q["r"] for x in _x(q)]
            for i in range(4):
                atb[i] += z[i]
                for j in range(4):
                    ata[i][j] += z[i] * z[j]
        # A little ridge: a size term that never varies (every prompt the
        # same length) would otherwise leave the system singular.
        lam = 1e-6 * sum(ata[i][i] for i in range(4))
        beta = _solve([[v + (lam if i == j else 0.0) for j, v in enumerate(row)] for i, row in enumerate(ata)], atb)
        new = {}
        for g in groups:
            ratios = [q["r"] / size for q in data if q["g"] == g
                      if (size := sum(b * x for b, x in zip(beta, _x(q)))) > 0]
            new[g] = statistics.median(ratios) if ratios else s[g]
        ref = new[groups[0]]
        beta = [b * ref for b in beta]
        new = {g: v / ref for g, v in new.items()}
        if max(abs(new[g] - s[g]) for g in groups) < 1e-5:
            s = new
            break
        s = new
    resid = []
    for q in data:
        size = sum(b * x for b, x in zip(beta, _x(q)))
        if size > 0:
            resid.append((q, math.log(q["r"] / (s[q["g"]] * size))))
    lr = [math.log(q["r"]) for q, _ in resid]
    var_r = statistics.pvariance(lr) if len(lr) > 1 else 0.0
    var_e = statistics.pvariance([e for _, e in resid]) if len(resid) > 1 else 0.0
    by_block: dict[int, list[float]] = defaultdict(list)
    for q, e in resid:
        by_block[datetime.fromtimestamp(q["start"], timezone.utc).hour // 6].append(e)
    return {
        "slowdown": s,
        # seconds: fixed, per 1000 uncached prompt, per 1000 cached prompt, per 1000 output tokens
        "size_coefficients_s": dict(zip(("fixed", "per_1k_uncached", "per_1k_cached", "per_1k_output"), beta)),
        "r2_log": 1 - var_e / var_r if var_r else None,
        "residual_median_by_utc_block": {f"{b * 6:02d}-{b * 6 + 6:02d}h": statistics.median(v)
                                         for b, v in sorted(by_block.items())},
        "unpredicted": len(data) - len(resid),
    }


# --------------------------------------------------------------------------- #
# reading a curve
# --------------------------------------------------------------------------- #


def elasticities(s: dict[int, float | None], c_mean: dict[int, float]) -> list[dict]:
    pts = [(g, s[g]) for g in sorted(s) if s[g]]
    out = []
    for (g1, s1), (g2, s2) in zip(pts, pts[1:]):
        c1, c2 = c_mean[g1], c_mean[g2]
        out.append({"from": g1, "to": g2,
                    "e": 1 - math.log(s2 / s1) / math.log(c2 / c1) if c2 > c1 else None})
    return out


def classify(es: list[dict], share_from: dict[int, float],
             idle_below: float = 0.10, busy_from: float = 0.50) -> dict[str, Any]:
    """The knee is the first group entered with e < 0.5; w_log the share of
    requests in it and above."""
    knee = next((s["to"] for s in es if s["e"] is not None and s["e"] < 0.5), None)
    w = share_from.get(knee, 0.0) if knee is not None else 0.0
    if knee is not None and es and es[0]["e"] is not None and es[0]["e"] < 0.5:
        # Already past the knee between the two least loaded groups: every
        # request waits, including those in the reference group.
        w = 1.0
    cat = "idle" if w < idle_below else "busy" if w >= busy_from else "moderate"
    crossings = sum(1 for a, b in zip(es, es[1:]) if a["e"] is not None and b["e"] is not None
                    and (a["e"] < 0.5) != (b["e"] < 0.5))
    return {"knee_group": knee, "w_log": w, "category": cat, "crossings": crossings}


def analyse(reqs: list[dict], min_n: int) -> dict[str, Any]:
    creq = per_request_concurrency([(q["start"], q["end"]) for q in reqs])
    for q, c in zip(reqs, creq):
        q["c"] = c
    groups = assign_groups(reqs, min_n)
    if len(groups) < 2:
        return {"requests": len(reqs), "groups": groups,
                "note": "fewer than two concurrency groups with enough requests: nothing to compare"}
    members = {g: [q for q in reqs if q.get("g") == g] for g in groups}
    c_mean = {g: statistics.fmean(q["c"] for q in m) for g, m in members.items()}
    n = sum(len(m) for m in members.values())
    share_from = {g: sum(len(members[h]) for h in groups if h >= g) / n for g in groups}
    reg = fit_regression(reqs, groups)
    curves = {
        "raw": slowdown_raw(reqs, groups),
        "per_token": slowdown_per_token(reqs, groups),
        "bands": slowdown_bands(reqs, groups),
        "regress": reg["slowdown"],
        "tpot": slowdown_tpot(reqs, groups),
    }
    mix = {}
    for g, m in members.items():
        p = sum(q["u"] + q["k"] for q in m)
        mix[g] = {
            "requests": len(m), "c_mean": c_mean[g],
            "uncached_prompt_mean": statistics.fmean(q["u"] for q in m),
            "cached_prompt_mean": statistics.fmean(q["k"] for q in m),
            "output_mean": statistics.fmean(q["o"] for q in m),
            "output_median": statistics.median(q["o"] for q in m),
            "cached_share": sum(q["k"] for q in m) / p if p else None,
            "latency_median_s": statistics.median(q["r"] for q in m),
            "ttft_median_s": _median([q["ttft"] for q in m if q["ttft"] is not None]),
            "streamed_share": sum(1 for q in m if q["ttft"] is not None) / len(m),
        }
    es = {k: elasticities(v, c_mean) for k, v in curves.items()}
    return {
        "requests": len(reqs), "groups": groups, "share_from_group": share_from, "mix": mix,
        "slowdown": curves, "e": es,
        "verdict": {k: classify(v, share_from) for k, v in es.items()},
        "regression": {k: v for k, v in reg.items() if k != "slowdown"},
    }


def halves(reqs: list[dict], min_n: int) -> dict[str, Any]:
    """The same analysis on even and odd days: how much a curve moves."""
    out = {}
    for name, parity in (("even_days", 0), ("odd_days", 1)):
        part = [dict(q) for q in reqs if int(q["start"] // 86400) % 2 == parity]
        r = analyse(part, min_n) if part else {"requests": 0}
        out[name] = {"requests": r["requests"], "slowdown": r.get("slowdown"), "verdict": r.get("verdict")}
    return out


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #


def main(argv: list[str] | None = None) -> dict[str, Any]:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--file", default="")
    ap.add_argument("--vl-url", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--forwarded-to", default="", help="host:port")
    ap.add_argument("--hours", type=float, default=168)
    ap.add_argument("--end", default="", help="end of the window, ISO 8601 (default: now)")
    ap.add_argument("--auth-yaml", default="")
    ap.add_argument("--min-group", type=int, default=300, help="fewest requests a concurrency group needs")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    if not args.file and not (args.vl_url and args.model and args.forwarded_to):
        ap.error("give --file, or --vl-url with --model and --forwarded-to")

    statuses: dict[str, int] = {}
    if args.file:
        rows: Iterable[dict] = read_file(args.file)
    else:
        vl = VictoriaLogs(args.vl_url, vl_headers(args.auth_yaml))
        base = base_query(args.model, args.forwarded_to, args.hours, args.end)
        print("== three rows as logged:")
        for row in vl.rows(base + " | fields " + ", ".join(f'"{f}"' for f in FIELDS) + " | limit 3"):
            print("  ", json.dumps(row, ensure_ascii=False))
        # Every status, not only 200: a gateway that turns requests away is busy too.
        anyq = base.replace(' status:="200"', "")
        for row in vl.rows(anyq + " | stats by (status) count() as n"):
            statuses[str(row.get("status"))] = int(row.get("n") or 0)
        rows = vl.rows(base + " | fields " + ", ".join(f'"{f}"' for f in FIELDS))

    reqs, skipped = requests_of(rows)
    if not reqs:
        sys.exit(f"no usable rows ({skipped} skipped)")
    result = analyse(reqs, args.min_group)
    result["rows_skipped"] = skipped
    result["statuses"] = statuses
    result["window"] = {"hours": args.hours, "end": args.end or "now"}
    if len(result.get("groups", [])) >= 2:
        result["halves"] = halves(reqs, max(50, args.min_group // 2))
    print_summary(result)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1, default=str)
    return result


def _f(v, nd=2) -> str:
    return "-" if v is None else f"{v:.{nd}f}"


def print_summary(r: dict) -> None:
    print(f"== {r['requests']} requests ({r.get('rows_skipped', 0)} rows unusable); statuses {r.get('statuses')}")
    if "note" in r:
        print("  ", r["note"])
        return
    print("\nmix per concurrency group")
    print("C    reqs   C mean  uncached  cached  out mean  out p50  cached%  lat p50 s  ttft p50 s  streamed")
    for g in r["groups"]:
        m = r["mix"][g]
        print(f"{g:<4}{m['requests']:>6}{m['c_mean']:>8.2f}{m['uncached_prompt_mean']:>10.0f}"
              f"{m['cached_prompt_mean']:>8.0f}{m['output_mean']:>10.0f}{m['output_median']:>9.0f}"
              f"{_f(m['cached_share']):>9}{_f(m['latency_median_s']):>11}{_f(m['ttft_median_s']):>12}"
              f"{_f(m['streamed_share']):>10}")
    print("\nslowdown S(C) relative to the least loaded group, and e into each group")
    print("C    " + "".join(f"{k:>18}" for k in METHODS))
    for g in r["groups"]:
        cells = []
        for k in METHODS:
            e = next((x["e"] for x in r["e"][k] if x["to"] == g), None)
            cells.append(f"{_f(r['slowdown'][k].get(g))} (e {_f(e)})" if g != r["groups"][0]
                         else _f(r["slowdown"][k].get(g)))
        print(f"{g:<5}" + "".join(f"{c:>18}" for c in cells))
    print()
    for k in METHODS:
        v = r["verdict"][k]
        print(f"{k:<10} knee group {v['knee_group']}, w_log {v['w_log']:.2f} → {v['category']}"
              f" (e crosses 0.5 {v['crossings']}× after the first)")
    reg = r["regression"]
    print("\nregression: size coefficients (s)",
          ", ".join(f"{k} {v:.3f}" for k, v in reg["size_coefficients_s"].items()),
          f"; R² on log latency {_f(reg['r2_log'])}")
    print("   residual median by UTC block:",
          "  ".join(f"{b} {v:+.3f}" for b, v in reg["residual_median_by_utc_block"].items()))
    for name, h in (r.get("halves") or {}).items():
        if h.get("slowdown"):
            print(f"{name} ({h['requests']}): " + "; ".join(
                f"{k} " + "/".join(_f(h['slowdown'][k].get(g)) for g in r["groups"])
                + f" → {h['verdict'][k]['category']}" for k in METHODS))


if __name__ == "__main__":
    main()
