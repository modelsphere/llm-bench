"""Result format 1. Execution identity and decisions belong to the enclosing records."""

from math import prod
from typing import Literal, Self

from pydantic import Field, PositiveInt, StrictInt, model_validator

from .types import (
    Identifier,
    MetricCatalog,
    MetricInstance,
    MetricRef,
    Name,
    Text,
    _Model,
)

Axis = int | float | Text


class Reading(_Model):
    id: Identifier
    stat: Name | None = None
    dimensions: dict[Name, Text | int] = Field(default_factory=dict)
    value: float | int | bool | None
    reason: (
        Literal[
            "no_samples",
            "collection_failed",
            "no_stream_timing",
            "no_steady_window",
            "insufficient_coverage",
        ]
        | None
    ) = None

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.value is None) != (self.reason is not None):
            raise ValueError("provide either a value or a missing-value reason")
        return self

    def reference(self, instance: str) -> MetricRef:
        return MetricRef(
            instance=instance, id=self.id, stat=self.stat, dimensions=self.dimensions
        )


class Point(_Model):
    id: PositiveInt
    axes: dict[Name, Axis]
    phase: Literal["measure", "probe", "confirm"] = "measure"
    status: Literal["completed", "failed", "canceled", "timed_out"]
    reason: Name | None = None
    readings: list[Reading]

    @model_validator(mode="after")
    def check(self) -> Self:
        if (self.status != "completed") != (self.reason is not None):
            raise ValueError("only unsuccessful points require a reason")
        keys = {
            (r.id, r.stat, tuple(sorted(r.dimensions.items()))) for r in self.readings
        }
        if len(keys) != len(self.readings):
            raise ValueError("duplicate reading")
        return self


class ModuleMeasurement(_Model):
    """Specialized modules may subclass this with a typed extension."""

    version: StrictInt
    points: list[Point] = Field(min_length=1)

    @model_validator(mode="after")
    def check(self) -> Self:
        if self.version != 1:
            raise ValueError("unsupported measurement version")
        if any(a.id >= b.id for a, b in zip(self.points, self.points[1:])):
            raise ValueError("point IDs must increase in execution order")
        return self

    def validate_for(self, catalog: MetricCatalog, instance: str) -> None:
        item = next((i for i in catalog.instances if i.instance == instance), None)
        if item is None or item.capabilities is None:
            raise ValueError("instance has no metric declaration")
        definitions = {d.id: d for d in catalog.definitions}
        # Rows never overlap and references are unique. Count the Cartesian product
        # without expanding an untrusted catalog or inventing missing values.
        count = sum(
            max(1, len(row.statistics)) * prod(len(v) for v in row.dimensions.values())
            for row in item.capabilities
        )
        for point in self.points:
            validate_axes(item, point.axes)
            for r in point.readings:
                catalog.resolve(r.reference(instance))
                if r.value is not None:
                    definitions[r.id].validate_value(r.value)
            if point.status == "completed" and len(point.readings) != count:
                raise ValueError("completed point missing declared readings")

    def validate_single(
        self,
        catalog: MetricCatalog,
        instance: str,
        axes: dict[str, Axis],
        *,
        completed: bool,
    ) -> None:
        """Bind a fixed operating point to the accepted parameters and run status."""
        self.validate_for(catalog, instance)
        if len(self.points) != 1 or self.points[0].phase != "measure":
            raise ValueError("expected a single measurement point")
        point = self.points[0]
        if point.axes != axes or any(
            type(axes[k]) is not type(v) for k, v in point.axes.items()
        ):
            raise ValueError("unexpected point axes")
        if (point.status == "completed") != completed:
            raise ValueError("inconsistent point status")

    def payload(self) -> dict:
        # value:null is evidence. Do not use exclude_none here.
        return self.model_dump(mode="json", exclude_unset=True)


def validate_axes(item: MetricInstance, axes: dict[str, Axis]) -> None:
    kinds = {"integer": int, "float": float, "string": str}
    if item.axes.keys() != axes.keys() or any(
        type(axes[k]) is not kinds[kind] for k, kind in item.axes.items()
    ):
        raise ValueError("point axes do not match the metric catalog")
    if "concurrency" in axes and (
        type(axes["concurrency"]) is not int or axes["concurrency"] < 1
    ):
        raise ValueError("invalid concurrency axis")
