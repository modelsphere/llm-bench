"""Resolve the same capabilities for previews and publication, without running a module."""

from llm_metric_schema import (
    MetricCatalog,
    MetricDefinition,
    MetricInstance,
    instance_names,
    registry,
)

from bench.modules import get_module


def build_catalog(modules) -> MetricCatalog:
    return describe_modules(modules)[0]


def describe_modules(modules) -> tuple[MetricCatalog, list[dict]]:
    ordered = sorted(modules, key=lambda m: (m.order_index, getattr(m, "id", 0)))
    keys = instance_names([m.module_name for m in ordered])
    instances = []
    inputs = []
    extensions = {}
    for key, module in zip(keys, ordered, strict=True):
        cls = get_module(module.module_name)
        params = cls.ParamsSchema.model_validate(module.params_json or {})
        inputs.append(params.model_dump(mode="json"))
        metrics = cls.describe_metrics(params)
        instances.append(
            MetricInstance(
                instance=key,
                module_name=module.module_name,
                benchmark_module_id=getattr(module, "id", None),
                **metrics.model_dump(),
            )
        )
        namespace = cls.metric_namespace or cls.name
        for raw in cls.metric_definitions:
            definition = MetricDefinition.model_validate(raw)
            if not definition.id.startswith(namespace + "."):
                raise ValueError(f"invalid extension namespace for {cls.name}")
            # Repeated instances and related modules may share an identical definition.
            if extensions.setdefault(definition.id, definition) != definition:
                raise ValueError(
                    f"conflicting extension definition for {definition.id}"
                )
    definitions = registry(tuple(extensions.values()))
    used = {cap.id for instance in instances for cap in instance.capabilities or []}
    catalog = MetricCatalog(
        # Let MetricCatalog identify undefined capability IDs with its normal
        # validation error, instead of raising a dict lookup error here.
        definitions=[definitions[k] for k in sorted(used) if k in definitions],
        instances=instances,
    )
    return catalog, inputs
