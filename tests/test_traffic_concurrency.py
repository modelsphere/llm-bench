"""scripts/traffic_concurrency.py: request-weighted concurrency and session
coverage, on hand-made traffic."""
from __future__ import annotations

import importlib.util
import json
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "traffic_concurrency.py"
_spec = importlib.util.spec_from_file_location("traffic_concurrency", _PATH)
tc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tc)


def test_c_req_counts_the_load_each_request_meets():
    # A lone request, then three fully overlapping ones.
    spans = [(0, 10), (100, 110), (100, 110), (100, 110)]
    assert tc.per_request_concurrency(spans) == [1.0, 3.0, 3.0, 3.0]


def test_c_req_averages_over_the_request_lifetime():
    # B overlaps the second half of A: A meets 1 then 2, so 1.5.
    a, b = tc.per_request_concurrency([(0, 10), (5, 15)])
    assert a == 1.5 and b == 1.5


def test_back_to_back_requests_do_not_overlap():
    assert tc.per_request_concurrency([(0, 5), (5, 10)]) == [1.0, 1.0]


def test_quiet_backend_typical_concurrency_is_not_zero():
    # Idle most of the time, with bursts of three: a time median says 0.
    spans = []
    for k in range(10):
        t = k * 1000
        spans += [(t, t + 10)] * 3
    s = tc.summarize([a for a, _ in spans], [b for _, b in spans])
    assert s["c_typ"] == 3.0 and s["c_typ_rounded"] == 3
    assert s["in_flight_time_mean"] < 0.1
    assert s["share_at_or_above"][3] == 1.0 and s["share_at_or_above"][4] == 0.0


def test_peak_is_read_in_the_busiest_hours():
    spans = [(h * 3600, h * 3600 + 10) for h in range(20)]             # one at a time
    spans += [(30 * 3600 + i, 30 * 3600 + i + 100) for i in range(50)]  # one busy hour
    s = tc.summarize([a for a, _ in spans], [b for _, b in spans])
    assert s["c_typ"] > 1
    assert s["c_peak"] > 40
    assert s["busy_hours"] == [tc.datetime.fromtimestamp(30 * 3600, tc.timezone.utc).strftime("%Y-%m-%d %H:00")]


def test_sessions_by_message_prefix():
    u1 = {"role": "user", "content": "a"}
    a1 = {"role": "assistant", "content": "b"}
    u2 = {"role": "user", "content": "c"}
    call = {"role": "assistant", "tool_calls": [{"id": "1"}]}
    res = {"role": "tool", "content": "r"}
    reqs = [
        (0, "app", [u1]),
        (5, "app", [u1, a1, u2]),             # chat turn 2
        (9, "app", [u1, a1, u2, call, res]),  # agent step after it
        (7, "other", [u1, a1, u2]),           # another caller: not this session
        (8, "app", [{"role": "user", "content": "x"}, a1, u2]),  # history never seen
    ]
    s = tc.session_coverage(reqs)
    assert s["requests"] == 5
    assert s["with_parent"] == 2
    assert s["orphans_with_history"] == 2


def test_reads_bodylog_records_from_a_file(tmp_path):
    rows = [{"ts": "2026-11-01T00:00:00+00:00", "rt": 10, "req_body": json.dumps({"messages": [{"role": "user", "content": "a"}]})},
            {"ts": "2026-11-01T00:00:05+00:00", "rt": 10, "req_body": json.dumps({"messages": [{"role": "user", "content": "b"}]})},
            {"raw_payload": {"ts": "2026-11-01T00:00:05+00:00", "rt": 10}}]
    p = tmp_path / "log.jsonl"
    p.write_text("\n".join(json.dumps(r) for r in rows))
    r = tc.main(["--file", str(p), "--sessions-hours", "1"])
    assert r["requests"] == 3
    assert r["c_req_max"] >= 2.5
    assert r["sessions"]["requests"] == 2


def test_query_window_ending_at_a_given_time():
    q = tc.base_query("m", "10.0.0.1:8050", 24, "2026-11-04T18:00:00Z")
    assert q.startswith("_time:[2026-11-03T18:00:00Z, 2026-11-04T18:00:00Z)")
    assert tc.base_query("m", "h:1", 2).startswith("_time:2h ")


def test_router_session_header_is_compared_with_chains():
    u1 = {"role": "user", "content": "a"}
    a1 = {"role": "assistant", "content": "b"}
    u2 = {"role": "user", "content": "c"}
    s = tc.session_coverage([(0, "", [u1], "s1"), (5, "", [u1, a1, u2], "s1"),
                             (6, "", [{"role": "user", "content": "z"}], "s2")])
    assert s["with_session_header"] == 3 and s["sessions_by_header"] == 2
    assert s["with_parent"] == 1 and s["parent_in_same_header_session"] == 1
