"""The live registry describes drafts. Published capabilities come from the seal."""

import hashlib
import json

from llm_metric_schema import MetricCatalog

from app.core.param_secrets import redact_params


def snapshot(modules: list, *, measurement_only: bool = False) -> dict:
    from bench.modules import get_module
    from bench.modules.catalog import describe_modules

    # Include effective public inputs so a change between preview and seal is
    # visible even if it happens to generate the same capability list.
    catalog, inputs = describe_modules(modules)
    params = [redact_params(p) for p in inputs]
    versions = [
        1 if get_module(i.module_name).measurement_provider else None
        for i in catalog.instances
    ]
    doc = catalog.model_dump(mode="json")
    # Drafts do not have database IDs yet.
    preview = catalog.model_dump(
        mode="json", exclude={"instances": {"__all__": {"benchmark_module_id"}}}
    )
    inputs = [preview, params, versions]
    if measurement_only:
        if not versions or not all(versions):
            raise ValueError("measurement-only requires a producer for every instance")
        inputs.append({"measurement_only": True})
    encoded = json.dumps(
        inputs, sort_keys=True, allow_nan=False, separators=(",", ":")
    )
    return {
        "catalog": doc,
        "measurement_versions": versions,
        "digest": catalog.digest(),
        "preview_digest": hashlib.sha256(encoded.encode()).hexdigest(),
    }


def stored_catalog(benchmark) -> dict | None:
    """Do not load live classes or infer a historical catalog from today's defaults."""
    saved = getattr(benchmark, "metric_catalog_json", None)
    if saved is None:
        return None
    if (
        not isinstance(saved, dict)
        or not isinstance(saved.get("catalog"), dict)
        or type(saved["catalog"].get("version")) is not int
    ):
        raise ValueError("missing metric catalog version")
    catalog = MetricCatalog.model_validate(saved["catalog"])
    expected = [
        (m.id, m.module_name)
        for m in sorted(benchmark.modules, key=lambda m: (m.order_index, m.id))
    ]
    if catalog.digest() != saved["digest"] or expected != [
        (i.benchmark_module_id, i.module_name) for i in catalog.instances
    ]:
        raise ValueError("inconsistent metric catalog")
    return saved
