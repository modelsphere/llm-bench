"""Freeze a public, credential-free result contract with the private execution inputs."""

from llm_metric_schema import MetricCatalog, RunBinding


def _binding(mod, item, params):
    run_id = mod["run_id"]
    if mod.get("measurement_version") != 1:
        return RunBinding(run_id=run_id, axes=None)
    from bench.modules import get_module

    plan = get_module(item.module_name).point_plan
    if plan:
        return RunBinding(run_id=run_id, **plan(params))
    return RunBinding(run_id=run_id, axes={k: getattr(params, k) for k in item.axes})


def measurement_only(submission) -> bool:
    snapshot = getattr(submission, "execution_snapshot_json", None) or {}
    return (snapshot.get("measurement_manifest") or {}).get("measurement_only") is True


def bind_measurements(document, catalog, effective):
    """Only bind providers explicitly present in this seal."""
    if catalog is None:
        return
    parsed = MetricCatalog.model_validate(catalog)
    bindings = []
    for mod, item, params in zip(
        document["modules"], parsed.instances, effective, strict=True
    ):
        binding = _binding(mod, item, params)
        binding.check_instance(item)
        bindings.append(binding)
    if any(b.enabled for b in bindings):
        # At submission time the mode moves into the signed-off result contract.
        only = document.pop("measurement_only", False)
        document["measurement_manifest"] = {
            "version": 2
            if any(b.grid or b.auto_max_concurrency for b in bindings)
            else 1,
            **({"measurement_only": True} if only else {}),
            "catalog": catalog,
            "bindings": [
                b.model_dump(mode="json", exclude_unset=True) for b in bindings
            ],
        }


def load_bindings(document):
    manifest = document.get("measurement_manifest")
    if manifest is None:
        if any(mod.get("measurement_version") for mod in document["modules"]):
            raise ValueError("missing measurement manifest")
        return {}
    catalog = MetricCatalog.model_validate(manifest["catalog"])
    if (
        manifest["version"] not in (1, 2)
        or catalog.digest() != document["metric_catalog_digest"]
    ):
        raise ValueError("wrong measurement catalog")
    result = {}
    for mod, item, raw in zip(
        document["modules"], catalog.instances, manifest["bindings"], strict=True
    ):
        binding = RunBinding.model_validate(raw)
        if manifest["version"] == 1 and (binding.grid or binding.auto_max_concurrency):
            raise ValueError("multiple points require manifest version 2")
        binding.check_instance(item)
        if (
            mod["id"] != item.benchmark_module_id
            or mod["module_name"] != item.module_name
            or mod["run_id"] != binding.run_id
            or binding.enabled != (mod.get("measurement_version") == 1)
        ):
            raise ValueError("wrong measurement binding")
        if binding.enabled:
            result[binding.run_id] = (catalog, item.instance, binding)
    return result


def producer_for(cls, capabilities):
    if cls.sealed_producer is not None:
        return cls.sealed_producer(set(capabilities))
    return cls.measurement_provider, cls.measurement_sources


def attach_measurement(module_cls, params, result, binding):
    catalog, instance, plan = binding
    if module_cls.measurement_provider is None:
        raise ValueError("missing measurement producer")
    item = next(i for i in catalog.instances if i.instance == instance)
    provider, _ = producer_for(module_cls, (c.id for c in item.capabilities or []))
    measured = provider(params, result)
    if measured is None:
        if result.error and not result.observations:
            return
        raise ValueError("module returned no structured measurement")
    result.measurement = plan.read(
        measured.payload(), catalog, item, completed=not result.error
    )
    reported = result.reported_point_id
    if reported is not None and reported not in {
        p.id for p in measured.points if p.status == "completed"
    }:
        raise ValueError("invalid native report point")


def store_measurement(run, result):
    if result.measurement is None:
        return
    run.measurement_json = result.measurement.payload()
    details = {
        str(i): p.details for i, p in enumerate(result.observations, 1) if p.details
    }
    context = {}
    if details:
        context["point_diagnostics"] = details
    if result.reported_point_id is not None:
        context["reported_point_id"] = result.reported_point_id
    run.point_context_json = context or None


def public_runs(submission):
    """Resolve even detached module FKs against the frozen run ID."""
    doc = submission.execution_snapshot_json or {}
    manifest = doc.get("measurement_manifest")
    if not manifest:
        return [(run, None) for run in submission.runs]
    rows = {r.id: r for r in submission.runs}
    return [
        (rows[binding["run_id"]], item)
        for binding, item in zip(
            manifest["bindings"], manifest["catalog"]["instances"], strict=True
        )
    ]
