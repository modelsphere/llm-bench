"""Rejected requests in a timed dataset: the gateway's 429s put back, so a
replay sees production's raw arrivals and not only what the gateway admitted.

A timed dataset keeps the requests one backend served. When the gateway's
concurrency limit rejects requests (429), the backend never sees them, and a
replay of its 200s shows the load the limit let through, not the load that
arrived. With `include_rejected`, the builder also reads the model's 429s in
the window and this module decides what becomes of each:

- **Attempts become turns.** A client retries: the 429s of one session with the
  same messages (system messages ignored: some clients stamp the time into
  them) within `follow_s` of the first are one rejected turn. Without a session
  id, the same messages alone.
- **A retry served in the window moves.** When the turn's retry was served by
  this backend inside the window, that request is already in the dataset; it
  arrived at the first 429, so its send time moves there (`waited_s` records
  the wait). Nothing is added.
- **A retry served by another backend** is that backend's request: not added.
- **Everything else is added**, at the first 429's time, for this backend's
  share of the model's traffic in the window (a 429 names no backend; a stable
  hash of the turn picks which ones, so a rebuild picks the same).

An added request never ran, so it has no output length to fix. In order of
preference: the served retry's own length (served after the window), the
length of the reply that later turns of the session carry (characters ×
tokens per character, calibrated on served turns of the same sessions), or a
draw from the window's served requests. A draw is not exact for one request
but right on average: tested on served requests of the busiest 429 hours, the
total output tokens per hour came out within ~0-2% overall, ~5-10% per hour.
It is not capped at the request's max_tokens: capping biased the total down
by ~8%.

Pure functions; the builder does the I/O.
"""
from __future__ import annotations

import hashlib
import json
import statistics
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Iterable

#: Tokens per character of a reply when the sessions give too few served turns
#: to calibrate on (measured on agent traffic, reasoning included: 0.63-0.69).
DEFAULT_TOKENS_PER_CHAR = 0.65
#: Served turns whose reply was seen again needed to trust a calibration.
MIN_CALIBRATION = 20


def _message_hash(m: dict) -> str:
    keep = {k: m.get(k) for k in ("role", "content", "tool_calls", "tool_call_id", "name")
            if m.get(k) is not None}
    return hashlib.blake2b(json.dumps(keep, sort_keys=True, ensure_ascii=False).encode("utf-8"),
                           digest_size=8).hexdigest()


def _reply_chars(m: dict) -> int:
    c = m.get("content")
    s = c if isinstance(c, str) else (json.dumps(c, ensure_ascii=False) if c else "")
    if m.get("tool_calls"):
        s += json.dumps(m["tool_calls"], ensure_ascii=False)
    return len(s)


def turn_key(messages: Any) -> tuple[str, dict[str, int]]:
    """A request's turn key and the replies it carries.

    The key hashes the messages without system/developer messages, so a retry
    whose system prompt carries a new timestamp is still the same turn. The
    replies: for each assistant message, the key of the messages before it
    (the turn it answered) and its length in characters. "" and {} when the
    request has no usable messages."""
    if not isinstance(messages, list):
        return "", {}
    h = hashlib.sha1()
    answers: dict[str, int] = {}
    n = 0
    for m in messages:
        if not isinstance(m, dict) or m.get("role") in ("system", "developer"):
            continue
        if m.get("role") == "assistant" and n:
            answers[h.copy().hexdigest()] = _reply_chars(m)
        h.update(_message_hash(m).encode())
        h.update(b"|")
        n += 1
    return (h.hexdigest() if n else ""), answers


@dataclass
class Attempt:
    """One 429 of the window."""
    start: float
    session: str
    key: str
    payload: Any = None          # the builder's record, for the turn's first attempt


@dataclass
class Turn:
    """A rejected request: its attempts collapsed."""
    start: float                 # the first 429
    session: str
    key: str
    attempts: int
    payload: Any = None


@dataclass
class WindowRequest:
    """A served request already in the dataset (this backend, in the window)."""
    index: int
    start: float
    session: str
    key: str


@dataclass
class Seen:
    """A later request of the same sessions, any backend of the model, inside
    or after the window (`status` as logged)."""
    start: float
    session: str
    key: str
    status: str
    backend: str
    output_tokens: int | None
    answers: dict[str, int] = field(default_factory=dict)


@dataclass
class Added:
    turn: Turn
    rt: float                    # for linking: when a later turn may follow it
    output_tokens: int
    output_source: str           # "retry" | "reply" | "drawn"


@dataclass
class Plan:
    shift: dict[int, tuple[float, int]] = field(default_factory=dict)   # index -> (first 429, attempts)
    added: list[Added] = field(default_factory=list)
    outcomes: Counter = field(default_factory=Counter)
    tokens_per_char: float = DEFAULT_TOKENS_PER_CHAR
    calibrated_on: int = 0


def collapse(attempts: Iterable[Attempt], follow_s: float) -> list[Turn]:
    """Attempts with the same session and turn key within `follow_s` of the
    first are one turn. An attempt without messages is a turn of its own."""
    turns: list[Turn] = []
    open_: dict[tuple[str, str], Turn] = {}
    for a in sorted(attempts, key=lambda a: a.start):
        if not a.key:
            turns.append(Turn(a.start, a.session, "", 1, a.payload))
            continue
        k = (a.session, a.key)
        t = open_.get(k)
        if t is not None and a.start - t.start <= follow_s:
            t.attempts += 1
            continue
        t = Turn(a.start, a.session, a.key, 1, a.payload)
        open_[k] = t
        turns.append(t)
    return turns


def kept_for_backend(turn: Turn, share: float) -> bool:
    """Whether this backend takes the turn, for its `share` of the model's
    traffic: a stable hash, so a rebuild of the same window keeps the same."""
    if share >= 1.0:
        return True
    if share <= 0.0:
        return False
    h = hashlib.sha1(f"{turn.session}|{turn.key}|{turn.start:.3f}".encode()).digest()
    return int.from_bytes(h[:8], "big") / 2 ** 64 < share


def calibrate(seen: list[Seen]) -> tuple[float, int]:
    """Tokens per character of a reply, from served turns whose reply a later
    request of the session carries: Σ output tokens / Σ reply characters."""
    replies: dict[tuple[str, str], int] = {}
    for s in seen:
        for k, chars in s.answers.items():
            replies.setdefault((s.session, k), chars)
    tok = chars = n = 0
    for s in seen:
        if s.status == "200" and s.output_tokens and s.key:
            c = replies.get((s.session, s.key))
            if c:
                tok += s.output_tokens
                chars += c
                n += 1
    if n < MIN_CALIBRATION or chars <= 0:
        return DEFAULT_TOKENS_PER_CHAR, n
    return tok / chars, n


def resolve(
    turns: list[Turn],
    window: list[WindowRequest],
    seen: list[Seen],
    *,
    backend: Iterable[str] | None,
    share: float,
    follow_s: float,
    pool: list[int],
    rt_typical: float,
    draw: "Any",
) -> Plan:
    """What becomes of each rejected turn (see the module docstring).

    `backend`: this dataset's backends (`host:port` or a bare host), or None
    for a dataset of every backend. `pool`: output lengths of the window's
    served requests, to draw from. `rt_typical`: a served request's typical
    latency, the time an added request is taken to run for linking. `draw`: a
    `random.Random`, for a reproducible build."""
    plan = Plan()
    plan.tokens_per_char, plan.calibrated_on = calibrate(seen)
    mine = _backend_matcher(backend)
    by_key: dict[tuple[str, str], list[WindowRequest]] = {}
    for w in window:
        if w.key:
            by_key.setdefault((w.session, w.key), []).append(w)
    seen_by_key: dict[tuple[str, str], list[Seen]] = {}
    replies: dict[tuple[str, str], list[tuple[float, int]]] = {}
    for s in seen:
        if s.key:
            seen_by_key.setdefault((s.session, s.key), []).append(s)
        for k, chars in s.answers.items():
            replies.setdefault((s.session, k), []).append((s.start, chars))

    for t in turns:
        k = (t.session, t.key)
        in_window = [w for w in by_key.get(k, []) if t.start < w.start <= t.start + follow_s] if t.key else []
        if in_window:
            w = min(in_window, key=lambda w: w.start)
            prev = plan.shift.get(w.index)
            if prev is None or t.start < prev[0]:
                plan.shift[w.index] = (t.start, t.attempts + (prev[1] if prev else 0))
            plan.outcomes["retry_in_window"] += 1
            continue
        served = sorted((s for s in seen_by_key.get(k, []) if s.status == "200"
                         and t.start < s.start <= t.start + follow_s), key=lambda s: s.start) if t.key else []
        if served and not mine(served[0].backend):
            plan.outcomes["served_by_another_backend"] += 1
            continue
        if not kept_for_backend(t, share):
            plan.outcomes["another_backends_share"] += 1
            continue
        later = sorted((r for r in replies.get(k, []) if t.start < r[0]), key=lambda r: r[0]) if t.key else []
        if served and served[0].output_tokens:
            out, src = served[0].output_tokens, "retry"
        elif later:
            out, src = max(1, round(later[0][1] * plan.tokens_per_char)), "reply"
        elif pool:
            out, src = draw.choice(pool), "drawn"
        else:
            plan.outcomes["no_output_length"] += 1
            continue
        rt = rt_typical
        if later:
            # The next turn came this long after the 429: the request cannot
            # have taken longer, or it could not have been answered by then.
            rt = max(0.001, min(rt, later[0][0] - t.start))
        plan.added.append(Added(t, rt, int(out), src))
        plan.outcomes["added"] += 1
    return plan


def _backend_matcher(backend: Iterable[str] | None):
    from app.datasets.victorialogs import backend_address

    wanted = [backend_address(b) for b in (backend or []) if str(b).strip()]
    if not wanted:
        return lambda _b: True

    def mine(value: str) -> bool:
        host, port = backend_address(value)
        return any(h.lower() == host.lower() and (not p or p == port) for h, p in wanted)
    return mine


def summarize(plan: Plan, *, attempts: int, turns: int, share: float, served: int) -> dict[str, Any]:
    src = Counter(a.output_source for a in plan.added)
    outs = [a.output_tokens for a in plan.added]
    return {
        "rows_429": attempts,
        "turns": turns,
        "backend_share": round(share, 4),
        "outcomes": dict(plan.outcomes),
        "added": len(plan.added),
        "moved": len(plan.shift),
        # Added requests against the served ones of the window: how much load
        # the gateway's limit kept away from this backend.
        "added_share": round(len(plan.added) / served, 4) if served else None,
        "output_source": dict(src),
        "output_tokens_p50": statistics.median(outs) if outs else None,
        "tokens_per_char": round(plan.tokens_per_char, 3),
        "calibrated_on": plan.calibrated_on,
    }
