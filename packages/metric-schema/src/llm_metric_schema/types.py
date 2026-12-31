"""Typed descriptions, never executable formulas. A row represents one valid combination."""

import hashlib
import json
import math
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*$")]
Identifier = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)?$")
]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Dimension = Literal["string", "integer"]
Category = Literal[
    "quality",
    "latency",
    "throughput",
    "reliability",
    "efficiency",
    "resource",
    "workload",
    "custom",
]
# Multipliers to the first unit of each family.
_UNITS = (
    {"ms": 1, "s": 1000, "us": 0.001},
    {"ms/token": 1, "s/token": 1000},
    {"token/s": 1, "token/min": 1 / 60},
    {"token/s/GPU": 1, "token/min/GPU": 1 / 60},
    {"request/s": 1, "request/min": 1 / 60},
    {"MPix/s": 1},
    {"cases/h": 1},
    {"ratio": 1, "percent": 0.01},
    {"count": 1},
    {"token": 1},
    {"bool": 1},
    {"char/s": 1},
    {"byte": 1, "MiB": 2**20, "GiB": 2**30},
    {"W": 1},
    {"J": 1},
)


def convert(value: int | float, source: str, target: str) -> float:
    """Convert a value or bound within the same metric, never infer its meaning."""
    if type(value) not in (float, int) or not math.isfinite(value):
        raise ValueError("expected a finite number")
    for units in _UNITS:
        if source in units and target in units:
            result = value * (units[source] / units[target])
            if not math.isfinite(result):
                raise ValueError("non-finite conversion")
            return result
    raise ValueError(f"unknown or incompatible units: {source}, {target}")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class MetricDefinition(_Model):
    id: Identifier
    category: Category
    name: Text
    description: Text
    type: Literal["float", "integer", "boolean"]
    unit: Text
    direction: Literal["higher", "lower"] | None
    min: int | float | None = None
    max: int | float | None = None
    statistics: list[Name] = Field(default_factory=list)
    dimensions: dict[Name, Dimension] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check(self) -> Self:
        convert(1, self.unit, self.unit)
        if self.category == "custom" and "." not in self.id:
            raise ValueError("custom metrics require a namespace")
        if len(set(self.statistics)) != len(self.statistics):
            raise ValueError("duplicate statistic")
        if (self.type == "boolean") != (self.unit == "bool"):
            raise ValueError("boolean metrics use bool")
        if self.type == "boolean" and (
            self.min is not None or self.max is not None or self.statistics
        ):
            raise ValueError("boolean metrics do not accept bounds or statistics")
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError("invalid range")
        return self

    def validate_value(self, value: object) -> None:
        if self.type == "boolean" and type(value) is bool:
            return
        if (
            type(value) not in (int, float)
            or self.type == "boolean"
            or (self.type == "integer" and type(value) is not int)
            or not math.isfinite(value)
        ):
            raise ValueError(f"{self.id}: invalid {self.type} value")
        if (self.min is not None and value < self.min) or (
            self.max is not None and value > self.max
        ):
            raise ValueError(f"{self.id}: out of range")


class MetricRef(_Model):
    instance: Text
    id: Identifier
    stat: Name | None = None
    dimensions: dict[Name, Text | int] = Field(default_factory=dict)


class MetricCapability(_Model):
    id: Identifier
    statistics: list[Name] = Field(default_factory=list)
    dimensions: dict[Name, list[Text | int]] = Field(default_factory=dict)
    description: Text | None = None

    def check_definition(self, definition: MetricDefinition) -> None:
        if (
            definition.id != self.id
            or bool(definition.statistics) != bool(self.statistics)
            or len(self.statistics) != len(set(self.statistics))
            or not set(self.statistics) <= set(definition.statistics)
        ):
            raise ValueError(f"{self.id}: invalid statistics")
        for key, values in self.dimensions.items():
            expected = {"string": str, "integer": int}.get(
                definition.dimensions.get(key)
            )
            if (
                not values
                or len(set(values)) != len(values)
                or any(type(v) is not expected for v in values)
            ):
                raise ValueError(f"{self.id}: invalid dimension {key}")

    def matches(self, ref: MetricRef) -> bool:
        return (
            ref.id == self.id
            and ref.stat in (self.statistics or [None])
            and self.dimensions.keys() == ref.dimensions.keys()
            and all(v in self.dimensions[k] for k, v in ref.dimensions.items())
        )


class ModuleMetrics(_Model):
    axes: dict[Name, Literal["integer", "float", "string"]] = Field(
        default_factory=dict
    )
    # None = not yet described. [] = explicitly no measurements.
    capabilities: list[MetricCapability] | None = None


class MetricInstance(ModuleMetrics):
    instance: Text
    module_name: Name
    benchmark_module_id: int | None = None


def instance_names(names: list[str]) -> list[str]:
    counts = {}
    result = []
    for name in names:
        n = counts[name] = counts.get(name, 0) + 1
        result.append(name if n == 1 else f"{name}#{n}")
    return result


class MetricCatalog(_Model):
    version: Literal[1] = 1
    definitions: list[MetricDefinition]
    instances: list[MetricInstance] = Field(min_length=1)

    @model_validator(mode="after")
    def check(self) -> Self:
        definitions = {d.id: d for d in self.definitions}
        if len(definitions) != len(self.definitions):
            raise ValueError("duplicate metric ID")
        if [i.instance for i in self.instances] != instance_names(
            [i.module_name for i in self.instances]
        ):
            raise ValueError("inconsistent module order")
        ids = [
            i.benchmark_module_id
            for i in self.instances
            if i.benchmark_module_id is not None
        ]
        if ids and (len(ids) != len(self.instances) or len(set(ids)) != len(ids)):
            raise ValueError("missing or duplicate module IDs")
        for item in self.instances:
            previous = []
            for row in item.capabilities or []:
                if row.id not in definitions:
                    raise ValueError(f"undefined metric {row.id}")
                row.check_definition(definitions[row.id])
                for other in previous:
                    if (
                        row.id == other.id
                        and row.dimensions.keys() == other.dimensions.keys()
                        and set(row.statistics or [None]).intersection(
                            other.statistics or [None]
                        )
                        and all(
                            set(v).intersection(other.dimensions[k])
                            for k, v in row.dimensions.items()
                        )
                    ):
                        raise ValueError(
                            f"{item.instance}: overlapping declarations for {row.id}"
                        )
                previous.append(row)
        return self

    def digest(self) -> str:
        payload = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
        )
        return hashlib.sha256(payload.encode()).hexdigest()

    def resolve(self, ref: MetricRef) -> MetricCapability:
        item = next((m for m in self.instances if m.instance == ref.instance), None)
        if item is None:
            raise ValueError("instance")
        rows = [r for r in item.capabilities or [] if r.id == ref.id]
        if not rows:
            raise ValueError("id")
        for row in rows:
            if row.matches(ref):
                return row
        if any(
            r.dimensions.keys() == ref.dimensions.keys()
            and all(v in r.dimensions[k] for k, v in ref.dimensions.items())
            for r in rows
        ):
            raise ValueError("stat")
        raise ValueError("dimensions")
