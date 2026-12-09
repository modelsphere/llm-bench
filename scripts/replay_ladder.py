#!/usr/bin/env python3
"""Replay a dataset at a ladder of fixed concurrencies and find the knee.

One endpoint, one dataset, read in file order:

  warm-up    the first `--warmup-requests` records, unmeasured, so shared
             prompt prefixes are in the engine's cache as they are in
             production
  sample     the next `--requests-per-level` records: the measured requests,
             the same ones at every level

Every level starts from the same state: the engine's prefix cache is flushed,
the warm-up is sent again, then the sample is sent closed-loop by C workers
(each takes the next request when its last one is done). So levels differ
only in C, never in which requests they measured or what the cache held.
`--repeat` runs some levels a second time the same way: how much a level
moves between two runs.

Per level it reports the wall clock (first dispatch to last completion),
latency over the whole sample (TTFT, end to end, time per output token), the
cached share of prompt tokens and two throughputs:

  whole level  the sample's work ÷ the wall clock. The work is the same at
               every level, so requests, output tokens and total tokens per
               second all give the same e: it is the wall clock that moves.
               Includes the drain, when fewer than C are left in flight.
  busy         completions while all C workers were busy (up to the last
               dispatch) ÷ that time. No drain, but it favours the requests
               that finish first, the short ones; none when the sample is not
               larger than C.

Between adjacent levels it reports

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
        --dataset frozen.jsonl.gz [--levels 1,2,4,8,16,32,64] \\
        [--requests-per-level 100] [--warmup-requests 100] \\
        [--repeat 2,8] [--no-flush] [--out ladder.json]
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

# Throughputs a knee is read from. The whole-level ones give the same e (the
# sample's work is fixed); they are all kept so that can be seen.
KNEE_KEYS = ("requests_per_s", "output_tpm", "total_tpm",
             "busy_requests_per_s", "busy_output_tpm", "busy_total_tpm")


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


def plan_slices(n_records: int, per_level: int, warmup: int) -> dict[str, Any]:
    """Index ranges into the dataset: the warm-up, then the sample every level
    sends. The two never overlap, so the warm-up never caches a measured
    request itself."""
    need = warmup + per_level
    if per_level < 1:
        raise ValueError("requests per level must be >= 1")
    if need > n_records:
        raise ValueError(
            f"the ladder needs {need} records ({warmup} warm-up + {per_level} per level) "
            f"but the dataset has {n_records}"
        )
    return {"warmup": (0, warmup), "sample": (warmup, need), "used": need}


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


def _tokens(rows: list[dict], key: str) -> int:
    return sum(int(r.get(key) or 0) for r in rows)


def _rates(rows: list[dict], seconds: float, prefix: str = "") -> dict[str, float | None]:
    if seconds <= 0:
        return {f"{prefix}requests_per_s": None, f"{prefix}output_tpm": None, f"{prefix}total_tpm": None}
    out, inp = _tokens(rows, "completion_tokens"), _tokens(rows, "prompt_tokens")
    return {
        f"{prefix}requests_per_s": len(rows) / seconds,
        f"{prefix}output_tpm": out * 60 / seconds,
        f"{prefix}total_tpm": (out + inp) * 60 / seconds,
    }


def level_stats(c: int, rows: list[dict], last_dispatch: float) -> dict[str, Any]:
    """`rows`: one per request with `t_dispatch`, `t_done` (seconds from the
    level's start) and the sender's result fields; `last_dispatch`: when the
    last request left, the end of the part where all C workers were busy."""
    ok = [r for r in rows if r.get("success")]
    wall = max((r["t_done"] for r in rows), default=0.0)
    # All C workers are busy until the last dispatch only if there was a
    # queue to dispatch from: a sample no larger than C has no busy part.
    busy_s = last_dispatch if len(rows) > c else 0.0
    in_busy = [r for r in ok if r["t_done"] <= busy_s]
    prompt = _tokens(ok, "prompt_tokens")
    tpot = [
        (r["total_ms"] - r["ttft_ms"]) / (r["completion_tokens"] - 1)
        for r in ok
        if r.get("ttft_ms") and r.get("total_ms") and (r.get("completion_tokens") or 0) > 1
    ]
    in_flight = sum(r["t_done"] - r["t_dispatch"] for r in rows)
    return {
        "concurrency": c,
        "requests": len(rows),
        "succeeded": len(ok),
        "failed": len(rows) - len(ok),
        "wall_s": round(wall, 2),
        "busy_s": round(busy_s, 2),
        "busy_completions": len(in_busy),
        **_rates(ok, wall),
        **_rates(in_busy, busy_s, "busy_"),
        "ttft_p50_ms": quantile([r.get("ttft_ms") for r in ok], 0.5),
        "ttft_p90_ms": quantile([r.get("ttft_ms") for r in ok], 0.9),
        "e2e_p50_ms": quantile([r.get("total_ms") for r in ok], 0.5),
        "e2e_p90_ms": quantile([r.get("total_ms") for r in ok], 0.9),
        "e2e_mean_ms": (sum(r["total_ms"] for r in ok) / len(ok)) if ok else None,
        "tpot_p50_ms": quantile(tpot, 0.5),
        "cached_share": _tokens(ok, "cached_tokens") / prompt if prompt else None,
        "prompt_tokens_mean": prompt / len(ok) if ok else None,
        "completion_tokens_mean": _tokens(ok, "completion_tokens") / len(ok) if ok else None,
        # Little's law check: how many were in flight on average over the
        # wall clock (below C by the drain).
        "in_flight_mean": in_flight / wall if wall > 0 else None,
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


def flush_cache(api_url: str, session, tries: int = 6) -> str:
    """Empty the engine's prefix cache: SGLang's /flush_cache, vLLM's
    /reset_prefix_cache. SGLang refuses while requests are in flight, so it
    is retried for a while. Says which answered, or "" when none did."""
    base = api_url.rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    for i in range(tries):
        for path in ("/flush_cache", "/reset_prefix_cache"):
            try:
                r = session.post(base + path, timeout=30)
                if r.status_code < 300:
                    return path
            except Exception:
                pass
        if i + 1 < tries:
            time.sleep(5)
    return ""


def main(argv: list[str] | None = None) -> dict[str, Any]:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--api-url", required=True, help="OpenAI base URL, e.g. http://host:port/v1")
    ap.add_argument("--model", required=True)
    ap.add_argument("--api-key", default="")
    ap.add_argument("--dataset", required=True)
    ap.add_argument("--levels", default="1,2,4,8,16,32,64")
    ap.add_argument("--requests-per-level", type=int, default=100)
    ap.add_argument("--warmup-requests", type=int, default=100)
    ap.add_argument("--warmup-concurrency", type=int, default=8)
    ap.add_argument("--repeat", default="", help="levels to run a second time, e.g. 2,8")
    ap.add_argument("--no-flush", action="store_true",
                    help="do not flush the prefix cache before each level (later levels then "
                         "find the sample cached by earlier ones)")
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
    plan = plan_slices(len(records), args.requests_per_level, args.warmup_requests)
    warmup = records[slice(*plan["warmup"])]
    sample = records[slice(*plan["sample"])]

    test = ReplayTest(
        api_url=args.api_url, model=args.model, api_key=args.api_key,
        output_dir=str(Path(args.out or ".").resolve().parent / "replay_ladder_out"),
        dataset_path=args.dataset, concurrency=max(levels), clean=args.clean,
        request_timeout=args.request_timeout, max_generation_tokens=args.max_generation_tokens,
    )
    url = join_endpoint(args.api_url, "chat/completions")
    send = test._send_request
    say = lambda msg: print(f"== {time.strftime('%H:%M:%S')} {msg}", flush=True)  # noqa: E731
    say(f"{len(records)} records; every level of {levels} sends the same {len(sample)} after "
        f"{'a flush and ' if not args.no_flush else ''}the same {len(warmup)} warm-up")

    def one_level(c: int, label: str) -> dict:
        t_step = time.monotonic()
        flushed = ""
        if not args.no_flush:
            flushed = flush_cache(args.api_url, test._session)
            if not flushed:
                # Without a flush this level would find the sample in the
                # cache an earlier level left: not the same starting state.
                raise SystemExit("the engine refused every prefix-cache flush; "
                                 "rerun with --no-flush to measure without one")
        t = time.monotonic()
        if warmup:
            run_level(send, url, warmup, args.warmup_concurrency)
        warm_s = time.monotonic() - t
        rows, last = run_level(send, url, sample, c)
        s = level_stats(c, rows, last)
        s["warmup_s"] = round(warm_s, 2)
        s["step_s"] = round(time.monotonic() - t_step, 2)
        s["flushed_via"] = flushed
        say(f"{label} C={c}: {s['succeeded']}/{s['requests']} ok, wall {s['wall_s']:.0f} s "
            f"(step {s['step_s']:.0f} s with warm-up {warm_s:.0f} s); "
            f"{fmt(s['requests_per_s'], 3)} req/s, busy {fmt(s['busy_requests_per_s'], 3)} req/s; "
            f"e2e p50 {fmt(s['e2e_p50_ms'])} ms, ttft p50 {fmt(s['ttft_p50_ms'])} ms, "
            f"cached {fmt(s['cached_share'], 2)}, in flight {fmt(s['in_flight_mean'], 1)}")
        return s

    started = time.time()
    ladder = [one_level(c, "ladder") for c in levels]
    repeats = [one_level(c, "repeat") for c in repeat]

    result: dict[str, Any] = {
        "started_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(started)),
        "args": {k: v for k, v in vars(args).items() if k != "api_key"},
        "records": len(records), "levels": ladder,
        "e": {k: elasticities(ladder, k) for k in KNEE_KEYS},
    }
    result["knee"] = {k: knee(v) for k, v in result["e"].items()}
    result["power_peak"] = {k: power_peak(ladder, k) for k in KNEE_KEYS}
    if repeats:
        by_c = {s["concurrency"]: s for s in ladder}
        result["repeat"] = [
            {"concurrency": r["concurrency"],
             **{f"{k}_change": (r[k] / by_c[r["concurrency"]][k] - 1)
                if r.get(k) and by_c[r["concurrency"]].get(k) else None
                for k in ("wall_s", "requests_per_s", "busy_requests_per_s", "e2e_p50_ms",
                          "ttft_p50_ms", "tpot_p50_ms", "cached_share")},
             "level": r}
            for r in repeats
        ]
    result["elapsed_s"] = round(time.time() - started, 1)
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
    print("\nC     wall s  step s   req/s  busy req/s  out tok/min  total tok/min  e2e p50 ms"
          "  ttft p50 ms  tpot p50  cached  in flight  e(whole)  e(busy req)")
    ew = {s["to"]: s["e"] for s in r["e"]["requests_per_s"]}
    eb = {s["to"]: s["e"] for s in r["e"]["busy_requests_per_s"]}
    for s in r["levels"]:
        c = s["concurrency"]
        print(f"{c:<5}{fmt(s['wall_s']):>7}{fmt(s['step_s']):>8}{fmt(s['requests_per_s'], 3):>8}"
              f"{fmt(s['busy_requests_per_s'], 3):>12}{fmt(s['output_tpm']):>13}{fmt(s['total_tpm']):>15}"
              f"{fmt(s['e2e_p50_ms']):>12}{fmt(s['ttft_p50_ms']):>13}{fmt(s['tpot_p50_ms'], 1):>10}"
              f"{fmt(s['cached_share'], 2):>8}{fmt(s['in_flight_mean'], 1):>11}"
              f"{fmt(ew.get(c), 2):>10}{fmt(eb.get(c), 2):>13}")
    for k, v in r["knee"].items():
        print(f"knee by {k}: C_full {fmt(v['c_full'], 1)} → {v['c_full_rounded']} "
              f"({v['reason']}; e crosses 0.5 {v['crossings']}×); power peaks at C={r['power_peak'][k]}")
    for rep in r.get("repeat", []):
        changes = ", ".join(f"{k[:-7]} {v * 100:+.1f}%" for k, v in rep.items()
                            if k.endswith("_change") and v is not None)
        print(f"repeat C={rep['concurrency']}: {changes}")
    print(f"elapsed {fmt(r.get('elapsed_s'))} s")


if __name__ == "__main__":
    main()
