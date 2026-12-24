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
