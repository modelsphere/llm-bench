"""A timed build with include_rejected: the gateway's 429s put back."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from app.datasets.builder import BuildProfile, build_dataset
from app.datasets.sources import _backend_of, matches
from bench.replay_test import dataset_feed
from bench.replay_test.log_replay_tool import load_extract_jsonl, recorded_completion_tokens

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
START = NOW.timestamp() - 3 * 3600
A, B = "http://10.0.0.1:8000", "http://10.0.0.2:8000"


class _Source:
    """Records filtered the way the bodylog files source reads the filters
    (`extra` is not applied: the builder filters sessions itself)."""
    timing_is_cheap = True

    def __init__(self, records):
        self.records = records

    def _between(self, filters, start, end):
        for r in self.records:
            ts = datetime.fromisoformat(r["ts"]).timestamp()
            if start.timestamp() <= ts < end.timestamp() and matches(r, filters):
                yield r

    def iter_timing(self, filters, start, end):
        return self._between(filters, start, end)

    def iter_window(self, filters, start, end, *, limit=0):
        return self._between(filters, start, end)

    def top_values(self, filters, start, end, fieldname, limit=50):
        assert fieldname == "forwarded_to"
        counts = {}
        for r in self._between(filters, start, end):
            b = _backend_of(r)
            counts[b] = counts.get(b, 0) + 1
        return sorted(counts.items(), key=lambda kv: -kv[1])

    def describe(self, *a, **k):
        return "fake"

    def close(self):
        pass


def _msgs(*turns, system="sys"):
    out = [{"role": "system", "content": system}]
    for i, text in enumerate(turns):
        out.append({"role": "user", "content": text})
        if i < len(turns) - 1:
            out.append({"role": "assistant", "content": f"answer to {text} " * 5})
    return out


_n = 0


def _rec(t, messages, *, session="", status=200, backend=A, rt=2.0, out=50):
    global _n
    _n += 1
    rec = {
        "request_id": f"r{_n}", "ts": datetime.fromtimestamp(t, timezone.utc).isoformat(),
        "rt": rt if status == 200 else 0.001, "status": status, "uri": "/v1/chat/completions",
        "model": "m", "forwarded_to": backend if status == 200 else "",
        "req_body": json.dumps({"model": "m", "messages": messages, "max_tokens": 512}),
        "req_headers": {"x-session": session} if session else {},
    }
    if status == 200:
        rec["resp_meta"] = {"usage": {"prompt_tokens": 1000, "completion_tokens": out}}
    else:
        rec["resp_body"] = '{"error":"concurrency limit exceeded","trigger":"realtime_1x"}'
    return rec


def _traffic():
    recs = []
    # Served traffic on both backends: sessions of three turns, 2 s apart.
    for s in range(80):
        backend = A if s % 2 == 0 else B
        t = START + 60 + s * 30
        for turn in range(3):
            q = [f"s{s} t{i}" for i in range(turn + 1)]
            recs.append(_rec(t, _msgs(*q), session=f"S{s}", backend=backend, out=40 + turn))
            t += 4.0
    # (1) Rejected twice, then served here 20 s later: one turn, moved.
    t1 = START + 600
    recs += [_rec(t1, _msgs("moved q"), session="M", status=429),
             _rec(t1 + 5, _msgs("moved q", system="sys 2"), session="M", status=429),
             _rec(t1 + 20, _msgs("moved q"), session="M", backend=A, out=77)]
    # (2) Rejected, then served by the other backend: that backend's request.
    t2 = START + 700
    recs += [_rec(t2, _msgs("b q"), session="BB", status=429),
             _rec(t2 + 10, _msgs("b q"), session="BB", backend=B)]
    # (3) Lost, but the session's next request carries its answer (here).
    t3 = START + 800
    recs += [_rec(t3, _msgs("lost q"), session="L", status=429),
             _rec(t3 + 30, _msgs("lost q", "next q"), session="L", backend=A)]
    # (4) Forty rejected requests without a session, never seen again.
    recs += [_rec(START + 900 + 10 * i, _msgs(f"gone {i}"), status=429) for i in range(40)]
    return recs


def _build(tmp_path, include_rejected=True):
    profile = BuildProfile(
        name="rej", layout="timed", sample_size=10_000, window_hours=6, min_records=10, min_buckets=0,
        session_field="req_headers.x-session", max_idle_gap_s=5.0, load_min_group=20,
        include_rejected=include_rejected)
    profile.filters.models = ["m"]
    profile.filters.forwarded_to = ["10.0.0.1:8000"]
    result = build_dataset(_Source(_traffic()), profile, feed_root=tmp_path, now=NOW, seed=1)
    assert result.status == "ready", result.error
    return result, list(load_extract_jsonl(dataset_feed.resolve_latest(tmp_path, "rej").path, lean=True))


def test_rejected_requests_are_put_back_moved_or_left_to_their_backend(tmp_path):
    result, lines = _build(tmp_path)
    summary = result.build.stats["timed"]
    rej = summary["rejected"]
    assert rej["rows_429"] == 44 and rej["turns"] == 43
    out = rej["outcomes"]
    assert out["retry_in_window"] == 1 and out["served_by_another_backend"] == 1
    # The other 41 are this backend's for its share of the model's traffic (A
    # served about half), picked by a stable hash.
    assert 0.45 < rej["backend_share"] < 0.55
    assert out.get("added", 0) + out.get("another_backends_share", 0) == 41
    assert rej["added"] == out.get("added", 0) > 0 and rej["moved"] == 1
    served = summary["requests"] - rej["added"]
    assert summary["missing"] == {"not_fetched": 0} and summary["missing_share"] == 0

    added = [m for m in lines if m.timing.get("origin") == "rejected"]
    moved = [m for m in lines if m.timing.get("origin") == "retried"]
    assert len(added) == rej["added"] and len(lines) == served + rej["added"]
    for m in added:
        # No logged latency (equivalent throughput must not read it as
        # production's load); an output length to fix the replay to.
        assert m.timing["rt_s"] is None and m.timing["rt_s_est"] > 0
        assert recorded_completion_tokens(m) and m.timing["rejected"]["output_source"] in ("reply", "drawn")
    # The moved retry goes out at its first 429, 20 s before it was served,
    # and keeps its own logged length.
    (mv,) = moved
    assert mv.timing["rejected"] == {"waited_s": 20.0, "attempts": 2}
    assert mv.timing["rt_s"] is None and mv.timing["rt_s_logged"] == 2.0
    assert recorded_completion_tokens(mv) == 77
    at = [m.timing["at_s"] for m in lines]
    assert at == sorted(at)
    # The figure's series counts them apart: put back (the moved retry with
    # them, as it arrived at its first 429) against the admitted ones, and the
    # in-flight load with them above the load production carried.
    series = summary["series"]
    assert sum(series["put_back"]) == rej["added"] + rej["moved"]
    assert sum(series["served"]) == served - rej["moved"]
    assert all(a >= b for a, b in zip(series["in_flight"], series["in_flight_served"]))
    assert sum(series["in_flight"]) > sum(series["in_flight_served"])


def test_a_put_back_request_is_waited_on_by_its_sessions_next_turn(tmp_path):
    _result, lines = _build(tmp_path)
    by_text = {}
    for k, m in enumerate(lines):
        last = json.loads(m.request_body)["messages"][-1]["content"]
        by_text[last] = (k, m)
    if "lost q" not in by_text:
        pytest.skip("this backend's share did not take the lost request")
    k, lost = by_text["lost q"]
    _k2, nxt = by_text["next q"]
    assert lost.timing["rejected"]["output_source"] == "reply"
    # The next turn follows it: it goes out after the put-back request ends
    # on the engine under test.
    assert nxt.timing["after"] == k and nxt.timing["session"] == "L"


def test_without_the_option_nothing_changes(tmp_path):
    result, lines = _build(tmp_path, include_rejected=False)
    assert "rejected" not in result.build.stats["timed"]
    assert not any(m.timing.get("origin") for m in lines)
