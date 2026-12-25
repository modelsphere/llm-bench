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

Build from this directory with `uv build --wheel` using uv 0.9.22.
The Core repository locks that exact wheel under backend/vendor until there
is a shared package release channel. Bump the version and refresh both locks
for each release. Do not edit a published wheel or overwrite its version.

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
single point with resolved parameter values. A grid or adaptive module also
registers point_plan and captures observations in execution order, before native
score calculation. A plan has exactly one of axes, grid or auto_max_concurrency.
An explicit null axes value is reserved for unconverted instances. Serialize
bindings with exclude_unset=True to retain that distinction.

Use RunBinding.read() on both sides of the API. A grid keeps the executed prefix,
including failed points. A deadline can leave unstarted levels outside it.
GuideLLM Auto keeps every retry. The search driver records the final confirmation
ID or null, independent of whether a completed confirmation satisfied its SLO.
A native report may refer to a different point. Never construct the confirmation
from the report, a matching concurrency, or the run duration.
