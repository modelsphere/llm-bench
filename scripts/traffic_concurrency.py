#!/usr/bin/env python3
"""How many requests one backend serves at once, from the gateway's logs.

For every logged request on one backend (one `forwarded_to`), the number of
requests in flight while it ran, averaged over its own lifetime:

    C(t)     = number of requests with start <= t < end
    C_req(r) = average of C(t) while request r runs (itself included)

and from that

    C_typ    median C_req over all requests in the window: the load a typical
             request is served under
    C_peak   median C_req over the requests in the busiest 5 % of hours
    share    for each c, the fraction of requests with C_req >= c (w, once the
             knee C_full is known, is share[C_full])

A median over time would say 0 on a backend that is idle most of the time;
weighting by requests gives the load users actually meet.

With `--sessions-hours N` it also reads the request bodies of the last N hours
and reports how many requests continue an earlier one: a request whose whole
message list is a prefix of a later request's is that request's parent. The
logs carry no session id, so this is the only way to rebuild sessions.

Sources: VictoriaLogs (`--vl-url`, LogsQL over HTTP, stdlib only, so it runs on
any host that reaches the store), or a JSONL file of bodylog records or replay
records (`--file`; `ts` and `rt` read from the record or its raw_payload).

Usage:
    python scripts/traffic_concurrency.py --vl-url http://host:9428 \\
        --model m --forwarded-to 10.0.0.1:8050 [--hours 168] [--sessions-hours 1] \\
        [--auth-yaml values.yaml] [--out traffic.json]
    python scripts/traffic_concurrency.py --file bodylog.jsonl
"""
from __future__ import annotations

import argparse
import base64
import bisect
import gzip
import hashlib
import json
import os
import statistics
import sys
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timezone
from typing import Any, Iterable, Iterator


# --------------------------------------------------------------------------- #
# concurrency
# --------------------------------------------------------------------------- #


def per_request_concurrency(spans: list[tuple[float, float]]) -> list[float]:
    """C_req for each (start, end) span, in input order.

    C(t) is a step function; its running integral I(t) is piecewise linear, so
    C_req = (I(end) - I(start)) / (end - start). A zero-length request counts
    the level at its start."""
    events: list[tuple[float, int]] = []
    for s, e in spans:
        events.append((s, 1))
        events.append((max(e, s), -1))
    # At a tie, ends before starts: back-to-back requests do not overlap.
    events.sort(key=lambda x: (x[0], x[1]))
    times: list[float] = []
    level_after: list[int] = []
    integral: list[float] = []
    cur, acc, prev = 0, 0.0, None
    for t, d in events:
        if prev is not None:
            acc += cur * (t - prev)
        cur += d
        if times and times[-1] == t:
            level_after[-1] = cur
            integral[-1] = acc
        else:
            times.append(t)
            level_after.append(cur)
            integral.append(acc)
        prev = t

    def integral_at(t: float) -> float:
        i = bisect.bisect_right(times, t) - 1
        if i < 0:
            return 0.0
        return integral[i] + level_after[i] * (t - times[i])

    out = []
    for s, e in spans:
        if e > s:
            out.append((integral_at(e) - integral_at(s)) / (e - s))
        else:
            i = bisect.bisect_right(times, s) - 1
            out.append(float(max(1, level_after[i] if i >= 0 else 1)))
    return out


def median(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def summarize(starts: list[float], ends: list[float], busy_fraction: float = 0.05) -> dict[str, Any]:
    spans = list(zip(starts, ends))
    creq = per_request_concurrency(spans)
    hours: Counter = Counter(int(s // 3600) for s in starts)
    n_busy = max(1, round(len(hours) * busy_fraction))
    busy = {h for h, _ in hours.most_common(n_busy)}
    peak = [c for s, c in zip(starts, creq) if int(s // 3600) in busy]
    top = max(creq) if creq else 0
    levels = sorted({1, 2, 3, 4, 6, 8, 12, 16, 24, 32, 48, 64, 96, 128} | set(range(1, min(int(top), 16) + 2)))
    share = {c: sum(1 for x in creq if x >= c) / len(creq) for c in levels if c <= top + 1} if creq else {}
    span = (max(ends) - min(starts)) if starts else 0.0
    busy_s = sum(e - s for s, e in spans)
    per_day: dict[str, list[float]] = defaultdict(list)
    for s, c in zip(starts, creq):
        per_day[datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%d")].append(c)
    return {
        "requests": len(creq),
        "window_hours": span / 3600,
        "c_typ": median(creq),
        "c_typ_rounded": max(1, round(median(creq))) if creq else None,
        "c_peak": median(peak),
        "c_peak_rounded": max(1, round(median(peak))) if peak else None,
        "busy_hours": sorted(datetime.fromtimestamp(h * 3600, timezone.utc).strftime("%Y-%m-%d %H:00")
                             for h in busy),
        "c_req_p90": statistics.quantiles(creq, n=10)[-1] if len(creq) >= 10 else None,
        "c_req_max": top,
        "share_at_or_above": share,
        # Time-weighted, for comparison: what a median over time would say.
        "in_flight_time_mean": busy_s / span if span > 0 else None,
        "c_typ_by_day": {d: median(v) for d, v in sorted(per_day.items())},
    }


# --------------------------------------------------------------------------- #
# sessions
# --------------------------------------------------------------------------- #


def _h(obj: Any) -> str:
    return hashlib.sha1(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def session_coverage(requests: Iterable[tuple]) -> dict[str, Any]:
    """(start, caller, messages[, session header]) in any order. A request continues an earlier
    one of the same caller when that one's whole message list is a proper
    prefix of its own (chat: + assistant + user; agents: + tool calls and
    results). When the router stamps a session id, it is compared with the
    chains: how many requests carry one, and how often a request's parent
    carries the same one."""
    seen: dict[str, set[str]] = defaultdict(set)
    session_of_hash: dict[str, str] = {}
    with_header = parent_same_session = 0
    per_session: Counter = Counter()
    total = with_parent = multi_turn_orphans = 0
    turns: Counter = Counter()
    for item in sorted(requests, key=lambda r: r[0]):
        _, caller, messages = item[:3]
        header = item[3] if len(item) > 3 else ""
        if not isinstance(messages, list) or not messages:
            continue
        total += 1
        if header:
            with_header += 1
            per_session[header] += 1
        known = seen[caller]
        prefix_hashes = [_h(messages[:k]) for k in range(1, len(messages))]
        parent = next((p for p in reversed(prefix_hashes) if p in known), None)
        if parent is not None:
            with_parent += 1
            if header and session_of_hash.get(parent) == header:
                parent_same_session += 1
        elif sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "assistant"):
            # History the log never saw the start of (or a client that trims it).
            multi_turn_orphans += 1
        turns[sum(1 for m in messages if isinstance(m, dict) and m.get("role") == "user")] += 1
        full = _h(messages)
        known.add(full)
        if header:
            session_of_hash[full] = header
    sizes = sorted(per_session.values())
    return {
        "with_session_header": with_header,
        "sessions_by_header": len(per_session),
        "requests_per_header_session_p50": statistics.median(sizes) if sizes else None,
        "requests_per_header_session_max": sizes[-1] if sizes else None,
        "parent_in_same_header_session": parent_same_session,
        "requests": total,
        "with_parent": with_parent,
        "parent_share": with_parent / total if total else None,
        "orphans_with_history": multi_turn_orphans,
        "user_turns_histogram": dict(sorted(turns.items())[:20]),
    }


# --------------------------------------------------------------------------- #
# sources
# --------------------------------------------------------------------------- #


def _ts(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def span_of(row: dict, time_field: str, duration_field: str, time_is: str) -> tuple[float, float] | None:
    """A row's (start, end): `time_field` is the start or the end of a request
    that took `duration_field` seconds."""
    src = row.get("raw_payload") if isinstance(row.get("raw_payload"), dict) else row
    t = _ts(src.get(time_field, row.get(time_field)))
    try:
        d = float(src.get(duration_field, row.get(duration_field)))
    except (TypeError, ValueError):
        return None
    if t is None or d < 0:
        return None
    return (t, t + d) if time_is == "start" else (t - d, t)


def messages_of(row: dict) -> list | None:
    body = row.get("req_body") or row.get("request_body")
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            return None
    return body.get("messages") if isinstance(body, dict) else None


def session_header_of(row: dict, name: str) -> str:
    """The value of the request header `name` (a session id set by the gateway), or ""."""
    if not name:
        return ""
    headers = row.get("req_headers") if isinstance(row.get("req_headers"), dict) else {}
    return str(row.get(f"req_headers.{name}") or headers.get(name) or "")


def caller_of(row: dict) -> str:
    headers = row.get("req_headers") if isinstance(row.get("req_headers"), dict) else {}
    return str(row.get("req_headers.x-appid") or headers.get("x-appid") or row.get("channel_id") or "")


def read_file(path: str) -> Iterator[dict]:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


class VictoriaLogs:
    def __init__(self, url: str, headers: dict[str, str]):
        self.url, self.headers = url.rstrip("/"), headers

    def rows(self, query: str) -> Iterator[dict]:
        req = urllib.request.Request(
            self.url + "/select/logsql/query",
            data=urllib.parse.urlencode({"query": query}).encode(), headers=self.headers)
        with urllib.request.urlopen(req, timeout=600) as resp:
            for line in resp:
                if line.strip():
                    yield json.loads(line)


def vl_headers(auth_yaml: str) -> dict[str, str]:
    """Credentials from a values file's `datasetBuilder.auth` (username and
    password, or token), else from VL_USER/VL_PASSWORD/VL_TOKEN."""
    auth: dict = {}
    if auth_yaml:
        import yaml  # only needed for this option
        with open(auth_yaml, encoding="utf-8") as fh:
            auth = ((yaml.safe_load(fh) or {}).get("datasetBuilder") or {}).get("auth") or {}
    user = auth.get("username") or os.getenv("VL_USER", "")
    password = auth.get("password") or os.getenv("VL_PASSWORD", "")
    token = auth.get("token") or os.getenv("VL_TOKEN", "")
    if user or password:
        return {"Authorization": "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()}
    if token:
        return {"Authorization": f"Bearer {token}"}
    return {}


def base_query(model: str, forwarded_to: str, hours: float, end: str = "") -> str:
    """The backend's successful chat requests in the `hours` before `end`
    (ISO 8601, UTC when no zone; empty = now)."""
    fwd = forwarded_to
    window = f"_time:{hours:g}h"
    if end:
        stop = datetime.fromtimestamp(_ts(end), timezone.utc)
        start = datetime.fromtimestamp(stop.timestamp() - hours * 3600, timezone.utc)
        window = f"_time:[{start:%Y-%m-%dT%H:%M:%SZ}, {stop:%Y-%m-%dT%H:%M:%SZ})"
    return (f'{window} model:="{model}" status:="200" '
            f'forwarded_to:in("http://{fwd}", "https://{fwd}", "{fwd}") uri:="/v1/chat/completions"')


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
    ap.add_argument("--time-field", default="ts")
    ap.add_argument("--duration-field", default="rt")
    ap.add_argument("--time-is", choices=("start", "end"), default="start")
    ap.add_argument("--replicas", type=int, default=1, help="divide by this many replicas behind the backend")
    ap.add_argument("--sessions-hours", type=float, default=0)
    ap.add_argument("--session-header", default="",
                    help="a request header carrying a session id, to compare the message-prefix chains with")
    ap.add_argument("--out", default="")
    args = ap.parse_args(argv)
    if not args.file and not (args.vl_url and args.model and args.forwarded_to):
        ap.error("give --file, or --vl-url with --model and --forwarded-to")

    if args.file:
        rows: Iterable[dict] = read_file(args.file)
    else:
        vl = VictoriaLogs(args.vl_url, vl_headers(args.auth_yaml))
        base = base_query(args.model, args.forwarded_to, args.hours, args.end)
        first = next(vl.rows(base + " | limit 1"), {})
        print("== fields of one row:", ", ".join(sorted(first)))
        rows = vl.rows(base + f" | fields _time, {args.time_field}, {args.duration_field}")

    starts, ends, skipped, offsets = [], [], 0, []
    for row in rows:
        sp = span_of(row, args.time_field, args.duration_field, args.time_is)
        if sp is None:
            skipped += 1
            continue
        starts.append(sp[0])
        ends.append(sp[1])
        # Which end of the request the store's own timestamp marks.
        logged = _ts(row.get("_time"))
        if logged is not None and len(offsets) < 2000:
            offsets.append(logged - sp[0])
    if not starts:
        sys.exit(f"no usable rows ({skipped} without {args.time_field}/{args.duration_field})")

    result = summarize(starts, ends)
    result["rows_skipped"] = skipped
    if offsets:
        result["logged_time_minus_start_s_median"] = statistics.median(offsets)
    if args.replicas > 1:
        for k in ("c_typ", "c_peak"):
            if result[k] is not None:
                result[k] /= args.replicas
                result[k + "_rounded"] = max(1, round(result[k]))
        result["replicas"] = args.replicas

    if args.sessions_hours > 0:
        if args.file:
            src: Iterable[dict] = read_file(args.file)
        else:
            q = base_query(args.model, args.forwarded_to, args.sessions_hours, args.end)
            header = f', "req_headers.{args.session_header}"' if args.session_header else ""
            src = vl.rows(q + f' | fields _time, {args.time_field}, req_body, "req_headers.x-appid"{header}')
        reqs = []
        for row in src:
            msgs = messages_of(row)
            t = _ts((row.get("raw_payload") or {}).get(args.time_field) if isinstance(row.get("raw_payload"), dict)
                    else row.get(args.time_field)) or _ts(row.get("_time")) or 0.0
            if msgs:
                reqs.append((t, caller_of(row), msgs, session_header_of(row, args.session_header)))
        result["sessions"] = session_coverage(reqs)
        result["sessions"]["hours"] = args.sessions_hours

    print_summary(result)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, indent=1)
    return result


def print_summary(r: dict) -> None:
    f = lambda v, nd=2: "-" if v is None else f"{v:.{nd}f}"  # noqa: E731
    print(f"== {r['requests']} requests over {r['window_hours']:.1f} h ({r['rows_skipped']} rows unusable)")
    if "logged_time_minus_start_s_median" in r:
        print(f"   the store's _time is {r['logged_time_minus_start_s_median']:.1f} s after the start, median")
    print(f"   C_typ {f(r['c_typ'])} → {r['c_typ_rounded']}   C_peak {f(r['c_peak'])} → {r['c_peak_rounded']}"
          f"   C_req p90 {f(r['c_req_p90'])}   max {f(r['c_req_max'])}")
    print(f"   in flight over time, mean {f(r['in_flight_time_mean'])} (what a time average would say)")
    print("   share of requests at or above c:",
          "  ".join(f"{c}:{s:.2f}" for c, s in r["share_at_or_above"].items()))
    print("   C_typ by day:", "  ".join(f"{d[5:]} {f(v, 1)}" for d, v in r["c_typ_by_day"].items()))
    s = r.get("sessions")
    if s:
        print(f"== sessions, last {s['hours']:g} h: {s['requests']} requests, {s['with_parent']} continue an "
              f"earlier one ({f(s['parent_share'])}); {s['orphans_with_history']} carry history with no "
              f"parent seen; user turns {s['user_turns_histogram']}")
        print(f"   session header on {s['with_session_header']} requests, {s['sessions_by_header']} "
              f"sessions (requests per session p50 {s['requests_per_header_session_p50']}, max "
              f"{s['requests_per_header_session_max']}); a parent in the same header session for "
              f"{s['parent_in_same_header_session']} of {s['with_parent']}")


if __name__ == "__main__":
    main()
