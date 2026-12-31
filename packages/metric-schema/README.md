# LLMBench metric schema

LLMBench owns the public metric definitions and the plain Pydantic types. This
package has no server, database, evaluator or plugin dependencies. Run the
contract tests in `platform/backend/tests/test_metric_schema.py` against both
consumers before publishing a version.

An ID describes one calculation. Document its population, denominator, time
window and weighting, then add an example against the producing module.
Changing the meaning requires a new ID. Category and labels are presentation
metadata. Units convert a reading or threshold within a metric only.

A module declares the supported subset in `describe_metrics(params)`. Use
separate capability rows for different dimension combinations, including
separate rows for the overall statistic and per-bucket statistics.
An undeclared module returns null capabilities. Empty capabilities explicitly
declare no metrics. A declared metric may still lack observations at runtime.

Package 0.3.2 adds the unit `MPix/s` for `video.output_pixel_rate`. This
counts millions of delivered pixels across every successful MP4 per second
of generation wall time. It has no conversion to token or request rates.

Package 0.3.1 adds the unit `cases/h`. A BFCL case can span multiple
requests, so this unit has no conversion to request rate. Newly sealed BFCL
catalogs declare `bfcl.passed_cases_per_hour`. Each completed point records
the native rate over generation time, excluding grading. Zero is a reading.
Missing telemetry is recorded as `collection_failed`. Previously sealed
catalogs keep their original producer and have no such capability.
The catalog and measurement format versions have not changed.

Build from this directory with `uv build --wheel` using uv 0.9.22.
The Core repository locks that exact wheel under backend/vendor until there
is a shared package release channel. Bump the version and refresh both locks
for each release. Do not edit a published wheel or overwrite its version.

## Try a module offline

Run the [synthetic module](../../bench/examples/measurements.py) from the
repository root. It uses the backend Python environment. Once dependencies
are installed, it needs no API, model endpoint, GPU or database.

```bash
uv run --project platform/backend python -m bench.examples.measurements
```

The fixed point contains `accuracy=0.5` and `example_match.cases=2`. Timing
collection is off, so `ttft` has no entry. The grid enables timing. Concurrency
1 records a mean TTFT of 42 ms. Concurrency 2 completes without stream timing
and records `{"id":"ttft","stat":"mean","value":null,"reason":"no_stream_timing"}`.
Neither a missing value nor a disabled metric contributes a zero.

### Connect a module to the worker

1. Start with `TestModule.ParamsSchema`. The platform builds `ModuleDescriptor`
   from the class. `GET /modules/{name}` shows defaults. Its `metrics_schema`
   describes native report keys such as `exact_match`. Keep these keys for
   existing reports and scoring. Preview a configured benchmark to see its
   actual capabilities, including any optional collection.
2. In `metric_provider(params)`, return `ModuleMetrics` with the point axes
   and the metric references available under those inputs. Use an existing
   `registry()` ID only when the calculation matches. Keep distinct rates or
   timing populations separate even if their units convert. Register new
   `MetricDefinition` entries in `metric_definitions` with the module name or
   `metric_namespace` as prefix. A missing definition raises an `undefined metric`
   error during local `build_catalog`. The HTTP preview hides detailed validation
   inputs because module parameters may contain credentials.
3. Keep per-point observations in execution order. Map them to `Reading` and
   `Point` in `measurement_provider(params, result)`. Set `phase` explicitly.
   The example simulates completed points only. For partial grids, keep the
   status and reason of each attempted failure and omit unstarted levels.
   See [BFCL and GuideLLM](../../bench/modules/scan_metrics.py) for those cases.
4. A direct `run()` returns `ModuleResult`. Its `to_dict()` is a legacy summary
   with placeholder `passed` and `score` before evaluation. For standalone
   evidence, call the producer and validate its `payload()` with the matching
   catalog and `RunBinding.read()` as in `example()`. The worker handles this
   step for submissions bound to a sealed producer.
5. Register the class in [MODULE_REGISTRY](../../bench/modules/__init__.py).
   The worker pins the module and producer source files. Include additional
   files that affect measurement in `measurement_sources`. The example registers
   only in its own process. For deployment, update API and worker together,
   [preview and seal](../../docs/api/for-autotune.md#publish-a-measurement-only-definition)
   a new definition, then verify the submission with the frozen manifest.

## Measurement format 1

A worker writes at most one ModuleMeasurement on a module run per submission
attempt. Keep identity, errors, native scores and later eligibility decisions on
their owning records. The submission snapshot supplies the instance and axes.
Point IDs increase in execution order. Repeated axis values are allowed.

Use ModuleMeasurement.validate_for(catalog, instance) before persisting or
consuming a result. For one fixed point use validate_single with the frozen
axes and expected completion status. A completed point needs one reading for
each declared reference. Unsupported references stay outside the catalog.
A missing observation has an explicit null value and reason. Use payload()
when serializing, since excluding null values would lose that distinction.

Only declare a count as an independent metric when the module already measures
it. Replay publishes one TTFT count per input bucket, shared by its statistics.
A new extension uses a stable module or family namespace regardless of category.
Run both test_metric_schema.py and test_measurement_schema.py with each installed
consumer.

## Fixed, grid and adaptive executions

Version 0.3.0 adds RunBinding and GuideLLMAutoMeasurement. Module authors
declare axes and capabilities from parameters. The default point plan is a
single point with resolved parameter values. Register `point_plan` to use a
different axis name or a grid of increasing positive integers. Only
`perf_guidellm_sweep` supports the adaptive `auto_max_concurrency` form in
this version. Capture observations in execution order before native scoring.
A plan has exactly one of axes, grid or auto_max_concurrency.
An explicit null axes value is reserved for unconverted instances. Serialize
bindings with exclude_unset=True to retain that distinction.

Use RunBinding.read() on both sides of the API. A grid keeps the executed prefix,
including failed points. A deadline can leave unstarted levels outside it.
GuideLLM Auto keeps every retry. The search driver records the final confirmation
ID or null, independent of whether a completed confirmation satisfied its SLO.
A native report may refer to a different point. Never construct the confirmation
from the report, a matching concurrency, or the run duration.
