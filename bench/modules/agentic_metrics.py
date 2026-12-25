"""Agentic measures visible text deltas, not tokenizer boundaries."""

from __future__ import annotations

from bench.modules.point_metrics import (
    capabilities,
    checked_count,
    checked_rate,
    count,
    ratio,
    reading,
    single_point,
)

_STATS = ["mean", "p50", "p99"]


def _latency(key, name, description):
    return dict(
        id=key,
        name=name,
        description=description,
        type="float",
        unit="ms",
        category="latency",
        min=0,
        direction="lower",
        statistics=_STATS,
    )


DEFINITIONS = (
    _latency(
        "agentic.time_to_first_text",
        "Time to first text",
        "Request start to the first nonempty visible text delta. Includes any API fallback.",
    ),
    _latency(
        "agentic.text_interval",
        "Time between text deltas",
        "Pooled intervals between consecutive visible text deltas within successful requests.",
    ),
    dict(
        id="agentic.output_character_rate",
        name="Output character rate",
        description="Mean of each successful request's visible character count divided by "
        "the positive interval from first to last text delta, including the first delta's text.",
        type="float",
        unit="char/s",
        category="throughput",
        min=0,
        direction="higher",
        statistics=["mean"],
    ),
    ratio(
        "agentic.uptime",
        "In-window success rate",
        "Successful requests divided by successful plus errored requests. "
        "Excludes empty streams and records received after the deadline.",
    ),
    count(
        "agentic.total_queries",
        "In-window requests",
        "Successful and errored requests in the uptime denominator.",
    ),
    count(
        "agentic.errored_queries",
        "Errored requests",
        "In-window failures other than streams without valid text.",
    ),
    count(
        "agentic.incomplete_queries",
        "Incomplete requests",
        "Empty streams in the window and all records received after the deadline.",
    ),
)


def describe(params):
    from llm_metric_schema import ModuleMetrics

    return ModuleMetrics(
        axes={"concurrency": "integer"}, capabilities=capabilities(DEFINITIONS)
    )


def measure(params, result):
    raw = result.metrics
    if result.error and not raw:
        return None
    window = raw.get("window_evidence") or {}
    # The native runner labels results with requested concurrency even when a
    # short dataset left some virtual users without work. Never publish that point.
    if (
        raw.get("reported_concurrency") != params.concurrency
        or checked_count(window, "nonempty_shards") != params.concurrency
    ):
        result.error = (
            "Agentic did not run at the submitted concurrency. Check dataset sharding."
        )
        return None
    total = checked_count(raw, "total_queries")
    errors = checked_count(raw, "errored_queries")
    incomplete = checked_count(raw, "incomplete_queries")
    if errors > total:
        raise ValueError("inconsistent Agentic uptime")
    readings = [
        reading("agentic.total_queries", total),
        reading("agentic.errored_queries", errors),
        reading("agentic.incomplete_queries", incomplete),
        reading(
            "agentic.uptime",
            checked_rate(raw, "uptime", total - errors, total),
            missing=None if total else "no_samples",
        ),
    ]
    for key, metric, observed in (
        ("ttft", "agentic.time_to_first_text", total > errors),
        ("itl", "agentic.text_interval", window.get("has_intervals")),
        (
            "output_cps",
            "agentic.output_character_rate",
            window.get("has_character_rate"),
        ),
    ):
        # Raw zero is ambiguous: it denotes either an actual zero or an empty population.
        missing = (
            None
            if observed is True
            else "no_samples"
            if observed is False
            else "collection_failed"
        )
        for stat in ["mean"] if key == "output_cps" else _STATS:
            suffix = "" if key == "output_cps" else "_ms"
            readings.append(
                reading(
                    metric, raw.get(f"{key}_{stat}{suffix}"), stat=stat, missing=missing
                )
            )
    return single_point({"concurrency": params.concurrency}, readings)
