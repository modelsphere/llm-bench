"""Validate recorded points against the plan accepted at submission time."""

from typing import Literal, Self

from pydantic import Field, PositiveInt, model_validator

from .measurement import Axis, ModuleMeasurement, validate_axes
from .types import MetricCatalog, MetricInstance, Name, _Model


class GuideLLMSearch(_Model):
    final_confirmation_point_id: PositiveInt | None
    stop_reason: Literal[
        "converged",
        "budget_exhausted",
        "round_limit",
        "confirmation_failed",
        "baseline_failed",
        "canceled",
        "timed_out",
        "worker_error",
    ]


class GuideLLMAutoMeasurement(ModuleMeasurement):
    extension: GuideLLMSearch

    @model_validator(mode="after")
    def validate_confirmation(self) -> Self:
        # A new probe or confirmation supersedes every earlier confirmation.
        if self.points[0].phase != "probe" or any(
            p.phase == "measure" for p in self.points
        ):
            raise ValueError("invalid Auto phase")
        last = self.points[-1]
        ref = self.extension.final_confirmation_point_id
        reason = self.extension.stop_reason
        if ref is not None:
            if (
                reason not in ("converged", "budget_exhausted")
                or last.phase != "confirm"
                or last.status != "completed"
                or last.id != ref
            ):
                raise ValueError("expected a completed final confirmation")
        elif reason == "converged":
            raise ValueError("missing final confirmation")
        if reason == "baseline_failed" and any(
            p.phase != "probe" or p.status == "completed" for p in self.points
        ):
            raise ValueError("inconsistent baseline failure")
        if reason == "confirmation_failed" and (
            last.phase != "confirm" or last.status not in ("failed", "timed_out")
        ):
            raise ValueError("missing failed confirmation")
        return self


class Grid(_Model):
    axis: Name
    levels: list[PositiveInt] = Field(min_length=1)

    @model_validator(mode="after")
    def check_levels(self) -> Self:
        if sorted(set(self.levels)) != self.levels:
            raise ValueError("grid levels must strictly increase")
        return self


class RunBinding(_Model):
    """Exactly one plan form on the wire. Explicit axes=null denotes a legacy instance."""

    run_id: PositiveInt
    axes: dict[Name, Axis] | None = None
    grid: Grid | None = None
    auto_max_concurrency: PositiveInt | None = None

    @model_validator(mode="after")
    def check_plan(self) -> Self:
        keys = self.model_fields_set - {"run_id"}
        if len(keys) != 1 or (
            keys != {"axes"} and self.grid is None and self.auto_max_concurrency is None
        ):
            raise ValueError("expected one measurement plan")
        return self

    @property
    def enabled(self) -> bool:
        return (
            self.axes is not None
            or self.grid is not None
            or self.auto_max_concurrency is not None
        )

    def check_instance(self, item: MetricInstance) -> None:
        if not self.enabled:
            return
        if item.capabilities is None:
            raise ValueError("missing capabilities for a bound instance")
        if self.grid:
            if item.axes != {self.grid.axis: "integer"}:
                raise ValueError("grid axis conflicts with module")
        elif self.auto_max_concurrency is not None:
            if item.module_name != "perf_guidellm_sweep" or item.axes != {
                "concurrency": "integer"
            }:
                raise ValueError("unexpected Auto plan")
        else:
            validate_axes(item, self.axes)

    def read(
        self,
        raw: dict,
        catalog: MetricCatalog,
        item: MetricInstance,
        *,
        completed: bool,
    ) -> ModuleMeasurement:
        self.check_instance(item)
        if self.auto_max_concurrency is not None:
            result = GuideLLMAutoMeasurement.model_validate(raw)
            result.validate_for(catalog, item.instance)
            if result.points[0].axes["concurrency"] != 1 or any(
                not 1 <= p.axes["concurrency"] <= self.auto_max_concurrency
                for p in result.points
            ):
                raise ValueError("Auto point outside search range")
            if completed and (
                result.extension.stop_reason
                in ("baseline_failed", "canceled", "timed_out", "worker_error")
                or not any(p.status == "completed" for p in result.points)
                or any(p.status == "canceled" for p in result.points)
            ):
                raise ValueError("aborted Auto run cannot be complete")
            return result
        result = ModuleMeasurement.model_validate(raw)
        if self.grid:
            result.validate_for(catalog, item.instance)
            observed = [p.axes[self.grid.axis] for p in result.points]
            if observed != self.grid.levels[: len(observed)] or any(
                p.phase != "measure" for p in result.points
            ):
                raise ValueError("unexpected grid point or order")
            if completed and (
                not any(p.status == "completed" for p in result.points)
                or any(p.status == "canceled" for p in result.points)
            ):
                raise ValueError("canceled or empty grid cannot be complete")
        elif self.axes is not None:
            # A failure after measurement (for example artifact persistence)
            # cannot erase a successful observation. The reverse is invalid.
            result.validate_single(
                catalog,
                item.instance,
                self.axes,
                completed=completed or result.points[0].status == "completed",
            )
        else:
            raise ValueError("unbound measurement")
        return result
