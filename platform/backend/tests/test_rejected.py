"""Rejected requests put back into a timed dataset (app.datasets.rejected)."""
from __future__ import annotations

import random

from app.datasets import rejected
from app.datasets.rejected import Attempt, Seen, Turn, WindowRequest

T0 = 1_800_000_000.0


def _msgs(*turns, system="sys"):
    out = [{"role": "system", "content": system}]
    for i, text in enumerate(turns):
        out.append({"role": "user", "content": text})
        if i < len(turns) - 1:
            out.append({"role": "assistant", "content": f"answer to {text}"})
    return out


def _key(*turns, system="sys"):
    return rejected.turn_key(_msgs(*turns, system=system))[0]


def test_a_turn_key_ignores_the_system_prompt_and_lists_the_replies():
    a, _ = rejected.turn_key(_msgs("q1", system="now is 10:00"))
    b, _ = rejected.turn_key(_msgs("q1", system="now is 10:01"))
    assert a and a == b
    assert _key("q1") != _key("q2")
    # The next turn carries the answer to q1: keyed by q1's turn key.
    _, answers = rejected.turn_key(_msgs("q1", "q2"))
    assert answers == {_key("q1"): len("answer to q1")}
    assert rejected.turn_key(None) == ("", {})
    assert rejected.turn_key([{"role": "system", "content": "x"}]) == ("", {})


def test_attempts_of_one_turn_collapse_within_the_follow_time():
    k = _key("q")
    turns = rejected.collapse([
        Attempt(T0, "s1", k), Attempt(T0 + 5, "s1", k), Attempt(T0 + 9, "s1", k),
        Attempt(T0 + 4000, "s1", k),            # a new turn, long after
        Attempt(T0 + 1, "s2", k),               # another session
        Attempt(T0 + 2, "", ""), Attempt(T0 + 3, "", ""),   # no messages: one turn each
    ], follow_s=1800)
    got = sorted((t.session, t.start - T0, t.attempts) for t in turns)
    assert got == [("", 2.0, 1), ("", 3.0, 1), ("s1", 0.0, 3), ("s1", 4000.0, 1), ("s2", 1.0, 1)]


def _resolve(turns, window=(), seen=(), *, backend=("10.0.0.1:8000",), share=1.0, pool=(100,), rt=5.0):
    return rejected.resolve(list(turns), list(window), list(seen), backend=list(backend) or None, share=share,
                            follow_s=1800, pool=list(pool), rt_typical=rt, draw=random.Random(1))


def test_a_retry_served_in_the_window_moves_to_its_first_rejection():
    k = _key("q")
    plan = _resolve([Turn(T0, "s", k, 3)], window=[WindowRequest(7, T0 + 60, "s", k)])
    assert plan.shift == {7: (T0, 3)} and not plan.added
    assert plan.outcomes == {"retry_in_window": 1}


def test_a_retry_served_by_another_backend_is_not_added():
    k = _key("q")
    seen = [Seen(T0 + 30, "s", k, "200", "10.0.0.2:8000", 80)]
    plan = _resolve([Turn(T0, "s", k, 1)], seen=seen)
    assert not plan.added and plan.outcomes == {"served_by_another_backend": 1}


def test_a_retry_served_here_after_the_window_is_added_with_its_own_length():
    k = _key("q")
    seen = [Seen(T0 + 30, "s", k, "200", "http://10.0.0.1:8000", 80)]
    plan = _resolve([Turn(T0, "s", k, 1)], seen=seen)
    assert [(a.output_tokens, a.output_source) for a in plan.added] == [(80, "retry")]


def test_a_lost_request_takes_the_reply_its_session_carries_or_a_draw():
    k1, k2 = _key("q1"), _key("other")
    # A later request of the session holds q1's answer: its length gives the
    # output, and the request cannot have run longer than until then.
    nxt = rejected.turn_key(_msgs("q1", "q2"))
    seen = [Seen(T0 + 2, "s", nxt[0], "200", "10.0.0.1:8000", 10, nxt[1])]
    plan = _resolve([Turn(T0, "s", k1, 1), Turn(T0, "t", k2, 1)], seen=seen, pool=[300], rt=5.0)
    by = {a.turn.key: a for a in plan.added}
    assert by[k1].output_source == "reply"
    assert by[k1].output_tokens == round(len("answer to q1") * rejected.DEFAULT_TOKENS_PER_CHAR)
    assert by[k1].rt == 2.0
    assert (by[k2].output_source, by[k2].output_tokens, by[k2].rt) == ("drawn", 300, 5.0)


def test_this_backends_share_of_the_rejections_is_stable():
    turns = [Turn(T0 + i, f"s{i}", _key(f"q{i}"), 1) for i in range(2000)]
    none = _resolve(turns, share=0.0)
    every = _resolve(turns, share=1.0)
    third = _resolve(turns, share=1 / 3)
    again = _resolve(turns, share=1 / 3)
    assert not none.added and len(every.added) == 2000
    assert 600 < len(third.added) < 730
    assert [a.turn.key for a in third.added] == [a.turn.key for a in again.added]


def test_a_dataset_of_every_backend_keeps_a_retry_served_anywhere():
    k = _key("q")
    seen = [Seen(T0 + 30, "s", k, "200", "10.0.0.9:8000", 40)]
    plan = _resolve([Turn(T0, "s", k, 1)], seen=seen, backend=())
    assert [(a.output_tokens, a.output_source) for a in plan.added] == [(40, "retry")]


def test_tokens_per_char_is_calibrated_on_served_turns_seen_again():
    seen = []
    for i in range(25):
        first = rejected.turn_key(_msgs(f"q{i}"))[0]
        nxt = rejected.turn_key(_msgs(f"q{i}", "more"))
        chars = len(f"answer to q{i}")
        seen.append(Seen(T0 + i, f"s{i}", first, "200", "b", chars // 2))
        seen.append(Seen(T0 + i + 1, f"s{i}", nxt[0], "200", "b", 5, nxt[1]))
    ratio, n = rejected.calibrate(seen)
    assert n == 25 and 0.4 < ratio < 0.5
    assert rejected.calibrate(seen[:10]) == (rejected.DEFAULT_TOKENS_PER_CHAR, 5)
