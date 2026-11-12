#!/usr/bin/env python3
"""Replay a dataset at a ladder of fixed concurrencies and find the knee.

One endpoint, one dataset, read in file order:

  warm-up    the first `--warmup-requests` records, unmeasured, so shared
             prompt prefixes are in the engine's cache as they are in
             production
  ladder     then one contiguous slice per level of
             `--requests-per-concurrency × C` records, sent closed-loop by C
             workers; every endpoint measured with the same arguments sees the
             same requests at the same level, and no request is sent twice
  repeat     optionally, after flushing the engine's prefix cache and warming
             up again, some levels once more on their own slices: how much a
             level moves between two runs

Per level it reports throughput over the level's steady part (from the C-th
completion to the last dispatch, so neither the ramp nor the drain counts),
latency (TTFT, end to end, time per output token; the first C completions,
the ramp, are left out) and the cached share of prompt tokens. Between
adjacent levels it reports

    e = ln(X2 / X1) / ln(C2 / C1)

the share of the extra concurrency that became throughput X (1: all of it,
0: none, it all became waiting). The knee, C_full, is where e falls through
0.5, interpolated on log concurrency; it is also where throughput ÷ latency
(Kleinrock's power) peaks, reported as a cross-check.

Requests are sent with the replay test's own sender (bench/tests/functional/
replay.py), so a request is built, streamed and counted exactly as in a
replay benchmark.

Usage:
    python scripts/replay_ladder.py --api-url http://host:port/v1 --model m \\
        --dataset frozen.jsonl.gz [--levels 1,2,4,8,16,32] \\
        [--requests-per-concurrency 20] [--warmup-requests 100] \\
        [--repeat 2,8] [--flush] [--out ladder.json]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import math
import sys
import threading
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# --------------------------------------------------------------------------- #
# plan
# --------------------------------------------------------------------------- #


def parse_levels(text: str) -> list[int]:
    levels = [int(x) for x in str(text).replace(" ", "").split(",") if x]
    if any(c < 1 for c in levels):
        raise ValueError("levels must be >= 1")
    if levels != sorted(set(levels)):
        raise ValueError("levels must be distinct and ascending")
    return levels


def plan_slices(n_records: int, levels: list[int], per_c: int, warmup: int) -> dict[str, Any]:
    """Index ranges into the dataset: the warm-up, then one contiguous slice per
    level. Refuses when the dataset is too short: a request sent twice would hit
    the cache it left behind."""
    need = warmup + sum(per_c * c for c in levels)
    if need > n_records:
        raise ValueError(
            f"the ladder needs {need} records ({warmup} warm-up + "
            f"{per_c} × {sum(levels)}) but the dataset has {n_records}; "
            "use fewer levels, fewer requests per concurrency or a larger dataset"
        )
    slices, at = {}, warmup
    for c in levels:
        slices[c] = (at, at + per_c * c)
        at += per_c * c
    return {"warmup": (0, warmup), "levels": slices, "used": at}


# --------------------------------------------------------------------------- #
# stats
# --------------------------------------------------------------------------- #


def quantile(values: list[float], q: float) -> float | None:
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    pos = (len(vals) - 1) * q
    lo, hi = math.floor(pos), math.ceil(pos)
    return vals[lo] + (vals[hi] - vals[lo]) * (pos - lo)


def level_stats(c: int, rows: list[dict], last_dispatch: float) -> dict[str, Any]:
    """`rows`: one per request with `t_dispatch`, `t_done` (seconds from the
    level's start) and the sender's result fields."""
    done = sorted(rows, key=lambda r: r["t_done"])
    ok = [r for r in done if r.get("success")]
    ramp = done[:c]
    steady_start = ramp[-1]["t_done"] if len(ramp) == c else 0.0
    steady_end = last_dispatch
    window = steady_end - steady_start
    if window <= 0:
        # Too few requests for a steady part: count the whole level.
        steady_start, window = 0.0, max(r["t_done"] for r in done) if done else 0.0
    in_window = [r for r in ok if steady_start < r["t_done"] <= steady_start + window]

    def tokens(rs, key):
        return sum(int(r.get(key) or 0) for r in rs)

    measured = ok[c:] if len(ok) > c else ok
    prompt = tokens(measured, "prompt_tokens")
    tpot = [
        (r["total_ms"] - r["ttft_ms"]) / (r["completion_tokens"] - 1)
        for r in measured
        if r.get("ttft_ms") and r.get("total_ms") and (r.get("completion_tokens") or 0) > 1
    ]
    minutes = window / 60 if window > 0 else 0
    out_tpm = tokens(in_window, "completion_tokens") / minutes if minutes else None
    in_tpm = tokens(in_window, "prompt_tokens") / minutes if minutes else None
    busy = sum(r["t_done"] - r["t_dispatch"] for r in rows)
    span = max((r["t_done"] for r in rows), default=0.0)
    return {
        "concurrency": c,
        "requests": len(rows),
        "succeeded": len(ok),
        "failed": len(rows) - len(ok),
        "steady_window_s": round(window, 2),
        "requests_per_s": len(in_window) / window if window > 0 else None,
        "output_tpm": out_tpm,
        "input_tpm": in_tpm,
        "total_tpm": (out_tpm + in_tpm) if out_tpm is not None else None,
        "ttft_p50_ms": quantile([r.get("ttft_ms") for r in measured], 0.5),
        "ttft_p90_ms": quantile([r.get("ttft_ms") for r in measured], 0.9),
        "e2e_p50_ms": quantile([r.get("total_ms") for r in measured], 0.5),
        "e2e_p90_ms": quantile([r.get("total_ms") for r in measured], 0.9),
        "e2e_mean_ms": (sum(r["total_ms"] for r in measured) / len(measured)) if measured else None,
        "tpot_p50_ms": quantile(tpot, 0.5),
        "cached_share": tokens(measured, "cached_tokens") / prompt if prompt else None,
        "prompt_tokens_mean": prompt / len(measured) if measured else None,
        "completion_tokens_mean": tokens(measured, "completion_tokens") / len(measured) if measured else None,
        # Little's law check: how many were in flight on average (≈ C).
        "in_flight_mean": busy / span if span > 0 else None,
    }


def elasticities(levels: list[dict], key: str) -> list[dict]:
    out = []
    for a, b in zip(levels, levels[1:]):
        x1, x2 = a.get(key), b.get(key)
        e = None
        if x1 and x2 and x1 > 0 and x2 > 0:
            e = math.log(x2 / x1) / math.log(b["concurrency"] / a["concurrency"])
        out.append({"from": a["concurrency"], "to": b["concurrency"],
                    "mid": math.sqrt(a["concurrency"] * b["concurrency"]), "e": e})
    return out


def knee(es: list[dict], target: float = 0.5) -> dict[str, Any]:
    """Where e falls through `target`, interpolated on log concurrency between
    the midpoints of the two pairs it falls between. `crossings` counts how
    often it does: more than one means the curve is too noisy to read."""
    vals = [s for s in es if s["e"] is not None]
    crossings = sum(1 for a, b in zip(vals, vals[1:]) if (a["e"] >= target) != (b["e"] >= target))
    for a, b in zip(vals, vals[1:]):
        if a["e"] >= target > b["e"]:
            frac = (a["e"] - target) / (a["e"] - b["e"])
            c = math.exp(math.log(a["mid"]) + frac * (math.log(b["mid"]) - math.log(a["mid"])))
            return {"c_full": c, "c_full_rounded": max(1, round(c)), "crossings": crossings,
                    "reason": "e crosses 0.5"}
    if vals and vals[0]["e"] < target:
        return {"c_full": None, "c_full_rounded": None, "crossings": crossings,
                "reason": "e is below 0.5 from the first step: the knee is below the lowest level"}
    return {"c_full": None, "c_full_rounded": None, "crossings": crossings,
            "reason": "e never falls below 0.5: the knee is above the highest level"}


def power_peak(levels: list[dict], key: str) -> int | None:
    """The level with the most throughput per unit of latency."""
    best = None
    for s in levels:
        if s.get(key) and s.get("e2e_mean_ms"):
            p = s[key] / s["e2e_mean_ms"]
            if best is None or p > best[0]:
                best = (p, s["concurrency"])
    return best[1] if best else None


# --------------------------------------------------------------------------- #
# run
# --------------------------------------------------------------------------- #


def run_level(sender, url: str, records: list, c: int) -> tuple[list[dict], float]:
    """Closed loop: C workers, each takes the next record when its last one
    is done. Returns per-request rows and the time of the last dispatch."""
    rows: list[dict] = []
    lock = threading.Lock()
    queue = iter(records)
    t0 = time.monotonic()
    last_dispatch = [0.0]

    def worker():
        while True:
            with lock:
                rec = next(queue, None)
                if rec is None:
                    return
                t_dispatch = time.monotonic() - t0
                last_dispatch[0] = t_dispatch
            res = sender(rec, url)
            row = dict(res)
            row["t_dispatch"] = t_dispatch
            row["t_done"] = time.monotonic() - t0
            with lock:
                rows.append(row)

    with concurrent.futures.ThreadPoolExecutor(max_workers=c) as pool:
        for f in [pool.submit(worker) for _ in range(c)]:
            f.result()
    return rows, last_dispatch[0]


def flush_cache(api_url: str, session) -> str:
    """Empty the engine's prefix cache: SGLang's /flush_cache, vLLM's
    /reset_prefix_cache. Best effort; says which answered."""
    base = api_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    for path in ("/flush_cache", "/reset_prefix_cache"):
        try:
            r = session.post(base + path, timeout=30)
            if r.status_code < 300:
                return path
        except Exception:
            pass
    return ""


def main(argv: list[str] | None = None) -> dict[str, Any]:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--api-url", required=True, help="OpenAI base URL, e.g. http://host:port/v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--levels", default="1,2,4,8,16,32,64")
    ap.add_argument("--requests-per-concurrency", type=int, default=20)
    ap.add_argument("--warmup-requests", type=int, default=100)
    ap.add_argument("--warmup-concurrency", type=int, default=8)
    ap.add_argument("--repeat", default="", help="levels to run again after a flush, e.g. 2,8")
    ap.add_argument("--flush", action="store_true", help="flush the prefix cache before each pass")
    ap.add_argument("--max-generation-tokens", type=int, default=0)
    ap.add_argument("--request-timeout", type=float, default=600.0)
    ap.add_argument("--clean", action="store_true")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)

    from bench.replay_test.log_replay_tool import load_extract_jsonl
    from bench.tests.functional.replay import ReplayTest
    from utils.api import join_endpoint

    levels = parse_levels(args.levels)
    repeat = parse_levels(args.repeat) if args.repeat else []
    if not set(repeat) <= set(levels):
        ap.error("--repeat levels must be ladder levels")
    records = list(load_extract_jsonl(args.dataset, lean=True))
    plan = plan_slices(len(records), levels, args.requests_per_concurrency, args.warmup_requests)

    test = ReplayTest(
        api_url=args.api_url, model=args.model, api_key=args.api_key,
        output_dir=str(Path(args.out or ".").resolve().parent / "replay_ladder_out"),
        dataset_path=args.dataset, concurrency=max(levels), clean=args.clean,
        request_timeout=args.request_timeout, max_generation_tokens=args.max_generation_tokens,
    )
    url = join_endpoint(args.api_url, "chat/completions")
    send = test._send_request
    say = lambda msg: print(f"== {time.strftime('%H:%M:%S')} {msg}", flush=True)  # noqa: E731
    say(f"{len(records)} records; ladder {levels} × {args.requests_per_concurrency} per C after "
        f"{args.warmup_requests} warm-up uses {plan['used']}")

    def warm():
        lo, hi = plan["warmup"]
        if hi > lo:
            t = time.monotonic()
            run_level(send, url, records[lo:hi], args.warmup_concurrency)
            say(f"warm-up: {hi - lo} requests in {time.monotonic() - t:.0f} s")

    def one_pass(which: list[int], label: str) -> list[dict]:
        if args.flush:
            say(f"{label}: prefix cache flush via {flush_cache(args.api_url, test._session) or 'nothing (not supported)'}")
        warm()
        out = []
        for c in which:
            lo, hi = plan["levels"][c]
            t = time.monotonic()
            rows, last = run_level(send, url, records[lo:hi], c)
            s = level_stats(c, rows, last)
            out.append(s)
            say(f"{label} C={c}: {s['succeeded']}/{s['requests']} ok in {time.monotonic() - t:.0f} s; "
                f"total {fmt(s['total_tpm'])} tok/min, {fmt(s['requests_per_s'], 3)} req/s, "
                f"e2e p50 {fmt(s['e2e_p50_ms'])} ms, ttft p50 {fmt(s['ttft_p50_ms'])} ms, "
                f"cached {fmt(s['cached_share'], 2)}, in flight {fmt(s['in_flight_mean'], 1)}")
        return out

    started = time.time()
    ladder = one_pass(levels, "ladder")
    repeats = one_pass(repeat, "repeat") if repeat else []

    result: dict[str, Any] = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "args": {k: v for k, v in vars(args).items() if k != "api_key"},
        "records": len(records), "levels": ladder,
        "e": {k: elasticities(ladder, k) for k in ("total_tpm", "output_tpm", "requests_per_s")},
    }
    result["knee"] = {k: knee(v) for k, v in result["e"].items()}
    result["power_peak"] = {k: power_peak(ladder, k) for k in ("total_tpm", "output_tpm", "requests_per_s")}
    if repeats:
        by_c = {s["concurrency"]: s for s in ladder}
        result["repeat"] = [
            {"concurrency": r["concurrency"],
             **{f"{k}_change": (r[k] / by_c[r["concurrency"]][k] - 1)
                if r.get(k) and by_c[r["concurrency"]].get(k) else None
                for k in ("total_tpm", "requests_per_s", "e2e_p50_ms", "ttft_p50_ms", "tpot_p50_ms")},
             "level": r}
            for r in repeats
        ]
    print_summary(result)
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=1))
        say(f"wrote {args.out}")
    return result


def fmt(v, nd: int = 0) -> str:
    if v is None:
        return "-"
    return f"{v:,.{nd}f}"


def print_summary(r: dict) -> None:
    print("\nC      req/s   total tok/min   out tok/min   e2e p50 ms   ttft p50 ms   tpot p50   cached   in flight   e(total)")
    es = {s["to"]: s["e"] for s in r["e"]["total_tpm"]}
    for s in r["levels"]:
        print(f"{s['concurrency']:<5}{fmt(s['requests_per_s'], 3):>8}{fmt(s['total_tpm']):>16}"
              f"{fmt(s['output_tpm']):>14}{fmt(s['e2e_p50_ms']):>13}{fmt(s['ttft_p50_ms']):>14}"
              f"{fmt(s['tpot_p50_ms'], 1):>11}{fmt(s['cached_share'], 2):>9}{fmt(s['in_flight_mean'], 1):>12}"
              f"{fmt(es.get(s['concurrency']), 2):>11}")
    for k, v in r["knee"].items():
        print(f"knee by {k}: C_full {fmt(v['c_full'], 1)} → {v['c_full_rounded']} "
              f"({v['reason']}; e crosses 0.5 {v['crossings']}×); power peaks at C={r['power_peak'][k]}")
    for rep in r.get("repeat", []):
        changes = ", ".join(f"{k[:-7]} {v * 100:+.1f}%" for k, v in rep.items()
                            if k.endswith("_change") and v is not None)
        print(f"repeat C={rep['concurrency']}: {changes}")


if __name__ == "__main__":
    main()
