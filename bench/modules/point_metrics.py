"""Small helpers for single-point modules. The producer declares the population."""

from __future__ import annotations


def count(key, name, description):
    return dict(
        id=key,
        name=name,
        description=description,
        type="integer",
        unit="count",
        category="workload",
        min=0,
        direction=None,
    )


def ratio(key, name, description, *, lower=False, category="reliability"):
    return dict(
        id=key,
        name=name,
        description=description,
        type="float",
        unit="ratio",
        category=category,
        min=0,
        max=1,
        direction="lower" if lower else "higher",
    )


def capabilities(definitions):
    return [dict(id=d["id"], statistics=d.get("statistics", [])) for d in definitions]


def reading(key, value, *, missing=None, **reference):
    from llm_metric_schema import Reading

    if missing or value is None:
        return Reading(
            id=key, value=None, reason=missing or "collection_failed", **reference
        )
    return Reading(id=key, value=value, **reference)


def single_point(axes, readings, *, failure=None):
    from llm_metric_schema import ModuleMeasurement, Point

    return ModuleMeasurement(
        version=1,
        points=[
            Point(
                id=1,
                axes=axes,
                phase="measure",
                readings=readings,
                status="failed" if failure else "completed",
                **({"reason": failure} if failure else {}),
            )
        ],
    )


def checked_rate(raw, key, numerator, denominator):
    if not denominator:
        return None
    value = raw.get(key)
    if type(value) not in (float, int) or value != numerator / denominator:
        raise ValueError(f"inconsistent rate: {key}")
    return value


def checked_count(raw, key):
    value = raw.get(key)
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid count: {key}")
    return value
