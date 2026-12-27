"""Offline author example. Run from the checkout with python -m bench.examples.measurements."""

import json
from types import SimpleNamespace

from llm_metric_schema import (
    MetricDefinition, ModuleMeasurement, ModuleMetrics, Point, Reading, RunBinding,
)
from pydantic import BaseModel, PositiveInt

from bench.modules import MODULE_REGISTRY, TestModule
from bench.modules.base import EndpointConfig, MetricDescriptor, ModuleResult, PointObservation
from bench.modules.catalog import build_catalog


class ExactMatch(TestModule):
    name = "example_match"
    display_name = "Exact match (synthetic)"
    description = "Compare two sample answers at each requested concurrency."

    class ParamsSchema(BaseModel):
        concurrency: PositiveInt = 1
        levels: list[PositiveInt] | None = None
        collect_timing: bool = False

    # Existing native reports still use this raw key. Public readings use accuracy.
    metrics_descriptors = [MetricDescriptor("exact_match", "Exact match", "ratio")]
    metric_definitions = (
        MetricDefinition(
            id="example_match.cases", name="Cases", category="workload",
            description="Number of answers compared at this point, including incorrect answers.",
            type="integer", unit="count", direction=None, min=0,
        ),
    )

    @staticmethod
    def metric_provider(params):
        rows = [{"id": "accuracy"}, {"id": "example_match.cases"}]
        if params.collect_timing:
            rows.append({"id": "ttft", "statistics": ["mean"]})
        return ModuleMetrics(axes={"concurrency": "integer"}, capabilities=rows)

    @staticmethod
    def point_plan(params):
        if params.levels is None:
            return {"axes": {"concurrency": params.concurrency}}
        return {"grid": {"axis": "concurrency", "levels": params.levels}}

    def run(self, endpoint, params, output_dir, progress_cb=None, cancel_event=None):
        result = ModuleResult()
        levels = params.levels if params.levels is not None else [params.concurrency]
        for level in levels:
            # Stand in for two calls. At level 2 neither response has stream timing.
            answers = ["blue", "red"]
            matches = answers.count("blue")
            raw = {"exact_match": matches / len(answers), "cases": len(answers)}
            if params.collect_timing and level != 2:
                raw["ttft_mean_ms"] = 42.0
            result.observations.append(PointObservation(level, "measure", metrics=raw))
        if len(result.observations) == 1:
            result.metrics = result.observations[0].metrics.copy()
        return result

    @staticmethod
    def measurement_provider(params, result):
        points = []
        for index, obs in enumerate(result.observations, 1):
            raw = obs.metrics
            readings = [
                Reading(id="accuracy", value=raw["exact_match"]),
                Reading(id="example_match.cases", value=raw["cases"]),
            ]
            if params.collect_timing:
                elapsed = raw.get("ttft_mean_ms")
                if elapsed is None:
                    readings.append(Reading(
                        id="ttft", stat="mean", value=None, reason="no_stream_timing",
                    ))
                else:
                    readings.append(Reading(id="ttft", stat="mean", value=elapsed))
            points.append(Point(
                id=index, axes={"concurrency": obs.level}, phase=obs.phase,
                status=obs.status, readings=readings,
            ))
        return ModuleMeasurement(version=1, points=points)


def example(**config):
    params = ExactMatch.ParamsSchema(**config)
    module = SimpleNamespace(module_name=ExactMatch.name, params_json=config, order_index=0)
    catalog = build_catalog([module])
    item = catalog.instances[0]
    binding = RunBinding(run_id=1, **ExactMatch.point_plan(params))
    binding.check_instance(item)
    raw = ExactMatch().run(EndpointConfig("", "synthetic"), params, output_dir="")
    measured = ExactMatch.measurement_provider(params, raw)
    return binding.read(measured.payload(), catalog, item, completed=not raw.error)


if __name__ == "__main__":
    # Register only in this example process. No changes to the deployed registry.
    MODULE_REGISTRY[ExactMatch.name] = ExactMatch
    print("Fixed point:", json.dumps(example().payload()))
    print("Grid:", json.dumps(example(levels=[1, 2], collect_timing=True).payload()))
