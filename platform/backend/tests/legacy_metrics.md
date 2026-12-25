# Legacy measurement inventory

The companion TSV describes the 448 static descriptors in the ten registered
modules at LLMBench 4ea254d4. Keep the order and both Replay retry rows. The
roles are native defaults, not allowed uses in an external ranking. Display
units are UI labels. A percent sign alone says nothing about storage scale.

- `direct` identifies a candidate with the same value under the stated conditions.
- `convert` requires the stated source unit, window, coverage or card evidence.
- `diagnostic` keeps the raw field for explanation or reconstruction.
- `review` blocks automatic conversion until the underlying calculation is verified.

Targets outside the Replay pilot are working names. This inventory is not an
executable alias table. For historic runs without the required inputs or source
version, keep the evidence and mark the mapping unresolved. Never infer zero,
a perfect score or a new observation. Test examples are in test_metric_baseline.py.

| Runtime source | Evidence and exceptions outside a flat descriptor list |
| --- | --- |
| bench/tests/functional/replay.py | For closed runs use `*_tpm_full_run` if steady state was requested. Map the unsuffixed rate to steady state only when `steady_state_applied=1`. Otherwise only the full run is known. Divide by 60 for token/s. Per-request speeds average successful rows. TTFT buckets require positive prompt counts, use avg as mean and omit P99. Empty buckets have no latency. |
| Replay timed | The unsuffixed deployment TPMs are null. Preserve schedule, warm-up, lag, coverage, equivalent curve and requests. Use the production-weighted equivalent TPM only when supported. Latencies include lag. Origin retry counts can overwrite client retry counts. Do not recover the latter from the former. |
| bench/modules/perf_guidellm*.py | GuideLLM 0.7.4 TPOT includes prefill. Keep reported, per-level, auto probe and confirmation observations separate. Do not substitute a peak for a missing SLO point. Concurrency-normalized throughput differs from a mean of request speeds. See tests/modules/test_perf_guidellm_auto.py and test_guidellm_measurement.py. |
| bench/bfcl/telemetry.py and tests/test_bfcl_scan.py | Preserve submission grid, attempt, nested cN observations, chosen level, coverage and cancellation. Case accuracy, HTTP attempts and first answer versus first generated token have separate populations. Missing total usage cannot be manufactured by normalization. |
| app/queue/jobs.py and app/core/card_normalize.py | A worker can add normalized rates to the summary and individual BFCL levels. Check baseline and physical card count. A verified eight-card basis of 1600 token/min is 200 token/min/GPU, independent of how many cards actually ran. |
| bench/tests/functional/opencompass.py | Use selected tasks, stream and sampling parameters. Keep per-task scores, Avg@K, Pass@K, counts, failures and cutoff rates distinct. A numeric refit_samples value cannot identify a task. Decode TPOT needs measured first-token timing and more than one token. |
| bench/tests/d_agentic.py and bench/tests/functional/long_output.py | Agentic uses characters per decode second and removes incomplete requests from uptime. Transport errors in the legacy length check also count as truncation. A length finish alone does not indicate a short response. |
| bench/tests/functional/fixed_request_probe.py and functional_acceptance.py | Hallucination requires an actual verdict. Tool success uses the configured request count. A successful transport alone does not qualify. Skipped functional checks have no numeric flag and are excluded from the denominator. |

Repeat instances are addressed in benchmark order. Preserve module row ID,
attempt and point as well as the display key. This inventory deliberately
leaves native score, redlines and stored historical results untouched.
