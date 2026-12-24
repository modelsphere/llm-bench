"""Submission inputs. Never reconstruct a queued benchmark from live module rows."""
from __future__ import annotations

import gzip
import hashlib
import inspect
import json
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from app.core.config import settings
from app.core.metric_catalog import stored_catalog
from app.core.module_caps import resolve_concurrency_override
from app.core.param_secrets import redact_params
from app.core.security import decrypt_api_key, encrypt_api_key
from bench.modules import get_module
from bench.replay_test import dataset_feed


class SnapshotError(ValueError):
    """Public, credential-free explanation of why execution is unsafe."""


def _digest(data):
    encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _implementation(cls):
    source = Path(inspect.getfile(cls))
    return f"{cls.__module__}.{cls.__qualname__}:{hashlib.sha256(source.read_bytes()).hexdigest()}"


def definition(benchmark):
    """Expand defaults before sealing. The short hash remains a legacy board key."""
    modules = []
    for mod in sorted(benchmark.modules, key=lambda m: (m.order_index, m.id)):
        try:
            cls = get_module(mod.module_name)
            params = cls.ParamsSchema(**(mod.params_json or {}))
        except (KeyError, ValueError, TypeError) as exc:
            raise SnapshotError(f"Invalid parameters or unavailable module: {mod.module_name}") from exc
        modules.append({
            "id": mod.id, "module_name": mod.module_name,
            "order_index": mod.order_index, "weight": str(mod.weight),
            "skip_if_prev_failed": bool(mod.skip_if_prev_failed),
            "implementation": _implementation(cls),
            "params_json": params.model_dump(mode="json"),
            "metric_configs_json": deepcopy(mod.metric_configs_json) or [
                asdict(rule) for rule in cls.default_metric_configs
            ],
        })
    if not modules:
        raise SnapshotError("Benchmark has no modules")
    document = {"id": benchmark.id, "version": benchmark.version, "modules": modules}
    try:
        catalog = stored_catalog(benchmark)
    except (KeyError, ValueError, TypeError) as exc:
        raise SnapshotError("Invalid sealed metric catalog") from exc
    # Absent for pre-catalog seals. Their original digest must remain verifiable.
    if catalog is not None:
        document["metric_catalog_digest"] = catalog["digest"]
    return document


def definition_digest(document):
    return _digest(document)


def _dataset(cls, params):
    fields = cls.dataset_feed_fields()
    if not fields:
        return None
    if getattr(params, fields.source) == fields.auto_value:
        profile = getattr(params, fields.profile).strip()
        build = dataset_feed.resolve_latest(None, profile)
        if not build or not build.sha256 or not build.build_id:
            raise SnapshotError(f"Rolling profile {profile!r} has no verifiable build")
        return build.to_pointer()
    path = Path(getattr(params, fields.path))
    # Uploaded / frozen datasets carry a sidecar with their uncompressed content hash.
    if path.is_absolute() and path.parent == dataset_feed.frozen_root(None):
        name = path.name.removesuffix(".gz").removesuffix(".jsonl")
        frozen = dataset_feed.resolve_frozen(None, name)
        if not frozen or not frozen.sha256 or Path(frozen.path) != path:
            raise SnapshotError("Frozen dataset is missing or has no content digest")
        return {"frozen": name, "sha256": frozen.sha256, "build_id": frozen.source_build_id}
    return None


def frozen_build(data):
    """Resolve the *saved filename* under this worker's mount, never latest.json."""
    def timestamp(value):
        return datetime.fromisoformat(value) if value else None

    path = dataset_feed.builds_dir(None, data["profile"]) / data["file"]
    if path.name != data["file"] or not path.is_file() or path.stat().st_size != data["bytes"]:
        raise SnapshotError("Submitted dataset build is unavailable")
    return dataset_feed.FeedBuild(
        profile=data["profile"], build_id=data["build_id"], path=str(path),
        records=data["records"], bytes=data["bytes"], sha256=data["sha256"],
        built_at=timestamp(data["built_at"]), window_start=timestamp(data.get("window_start")),
        window_end=timestamp(data.get("window_end")), stats=data.get("stats"),
    )


def verify_dataset(path, expected):
    opener = gzip.open if str(path).endswith(".gz") else open
    with opener(path, "rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != expected:
        raise SnapshotError("Submitted dataset content changed")


def freeze_submission(benchmark, submission, runs):
    """Run inside the transaction that holds the benchmark lock and allocated run IDs."""
    from app.queue.jobs import _apply_concurrency_override, _module_time_cap

    document = definition(benchmark)
    digest = definition_digest(document)
    extra = submission.extra_params or {}
    if (benchmark.sealed_digest and benchmark.sealed_digest != digest
            or extra.get("expected_benchmark_digest", digest) != digest):
        raise SnapshotError("Benchmark definition changed before submission")
    for mod, run in zip(document["modules"], runs, strict=True):
        name = mod["module_name"]
        if run.benchmark_module_id != mod["id"] or run.module_name != name:
            raise SnapshotError("Inconsistent benchmark module order")
        cls = get_module(name)
        values = mod.pop("params_json")
        if extra.get("bfcl_concurrency_grid"):
            if name != "bfcl_v4" or len(runs) != 1:
                raise SnapshotError("BFCL scan requires a standalone BFCL benchmark")
            values["concurrency_grid"] = extra["bfcl_concurrency_grid"]
        try:
            params = cls.ParamsSchema(**values)
            grid = getattr(params, "concurrency_grid", None)
            if grid and (max(grid) > settings.MAX_ALLOWED_CONCURRENCY
                         or resolve_concurrency_override(extra, name) is not None):
                raise SnapshotError("Invalid concurrency override for a scan")
            # Detail reports need the configured value as well as the effective override.
            run.params_json = redact_params(params.model_dump(mode="json"))
            params = _apply_concurrency_override(cls, params, submission, name)
        except ValueError as exc:
            raise SnapshotError(f"Invalid execution parameters for {name}") from exc
        mod["dataset"] = _dataset(cls, params)
        mod["run_id"] = run.id
        mod["time_cap"] = _module_time_cap(cls, params, name)
        # The worker can recover credentials via the same key as the endpoint.
        # Only the redacted copy is ever stored on a public run.
        mod["params_enc"] = encrypt_api_key(params.model_dump_json())
    if extra.get("expected_dataset_sha256"):
        hashes = [m["dataset"]["sha256"] for m in document["modules"] if m["dataset"]]
        if hashes != [extra["expected_dataset_sha256"]]:
            raise SnapshotError("Cannot confirm the exact dataset requested by this workspace")
    document["benchmark_digest"] = digest
    document["config_hash"] = benchmark.config_hash
    document["extra_params"] = deepcopy(extra)
    submission.execution_snapshot_json = {**document, "execution_digest": _digest(document)}


def submitted_modules(submission, runs):
    """Resolve by immutable run ID even if the old benchmark module is detached."""
    doc = deepcopy(submission.execution_snapshot_json)
    if not doc:
        raise SnapshotError("Legacy submission has no execution snapshot. Please re-submit.")
    if (doc.pop("execution_digest", None) != _digest(doc)
            or doc["id"] != submission.benchmark_id
            or doc["config_hash"] != submission.benchmark_config_hash
            or doc["extra_params"] != (submission.extra_params or {})):
        raise SnapshotError("Inconsistent execution snapshot. Please re-submit.")
    remaining = {run.id: run for run in runs}
    result = []
    for mod in doc["modules"]:
        run = remaining.pop(mod["run_id"], None)
        if not run or run.module_name != mod["module_name"] or run.submission_id != submission.id:
            raise SnapshotError("Missing or mismatched submission run")
        cls = get_module(mod["module_name"])
        if mod["implementation"] != _implementation(cls):
            raise SnapshotError("Worker module implementation changed. Please re-submit.")
        doc_params = decrypt_api_key(mod.pop("params_enc"))
        params = cls.ParamsSchema.model_validate_json(doc_params)
        mod["params_json"] = params.model_dump(mode="json")
        # Reject a validation or deployment change that would silently alter the inputs.
        if mod["params_json"] != json.loads(doc_params):
            raise SnapshotError("Frozen module parameters no longer validate identically")
        result.append(SimpleNamespace(**mod))
    if remaining or not result:
        raise SnapshotError("Inconsistent submission run count")
    return result
