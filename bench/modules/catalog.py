"""Resolve the same capabilities for previews and publication, without running a module."""

from llm_metric_schema import MetricCatalog, MetricInstance, instance_names, registry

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
        # Repeated instances of one module share the same extension definitions.
        extensions[cls.name] = cls.metric_definitions
    definitions = registry(tuple(d for group in extensions.values() for d in group))
    used = {cap.id for instance in instances for cap in instance.capabilities or []}
    catalog = MetricCatalog(
        definitions=[definitions[k] for k in sorted(used)], instances=instances
    )
    return catalog, inputs
