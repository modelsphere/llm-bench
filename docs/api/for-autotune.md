# LLMBench API for LLM AutoTune

LLMBench freezes the inputs and records the observations for each submission.
AutoTune selects a point, evaluates thresholds and computes improvement for
its own workspaces and tracks. See the [web workflow](../measurements.md)
and [metric schema](../../packages/metric-schema/README.md).

Paths below are relative to the backend. Through the web gateway, prefix them
with `/api`. Use `GET /openapi.json` on the backend for request schemas.
Authenticate with `Authorization: Bearer llmb_…` using a
[service account](../deploying.md#connecting-llm-autotune). A service key can
submit, preflight, and manage definitions it created. A personal API key
cannot preflight. Users can preflight through an interactive session.

## Publish a measurement-only definition

1. Read `GET /auth/me` for the caller ID. Use `GET /benchmarks/{slug}` to
   inspect an existing definition, including its owner, status and mode.
   `GET /benchmarks` lists active definitions. A service account sees only its
   own definitions at `GET /benchmarks/admin/benchmarks`.
2. Create with `POST /benchmarks/admin/benchmarks`. Save the returned
   `id` and `config_hash`. This JSON example uses a single BFCL instance.

```json
{
  "name": "BFCL smoke v1",
  "slug": "bfcl-smoke-v1",
  "version": "1",
  "status": "draft",
  "group_tags": ["Serving/BFCL"],
  "measurement_only": true,
  "modules": [{
    "module_name": "bfcl_v4",
    "order_index": 0,
    "params_json": {"task_set": "bfcl-v4-smoke-v1", "concurrency": 2},
    "weight": 0,
    "metric_configs": [],
    "skip_if_prev_failed": false
  }]
}
```

3. Preview with `POST /benchmarks/admin/benchmarks/metric-preview` using
   the saved `measurement_only` and `modules`. Inspect `metric_catalog` and
   retain `preview_digest`. A measurement-only definition requires a producer
   for each module, zero weight, no native metric rules and no skip chain.
4. Call `PUT /benchmarks/admin/benchmarks/{id}/seal` with query parameters
   `expected_config_hash` and `expected_preview_digest` from those responses.
   Save the returned `sealed_digest`. A stale preview or definition gives
   `409`. Read the definition again and review a fresh preview.
5. Use `PUT /benchmarks/admin/benchmarks/{id}` with `{"status":"active"}`.
   Metadata updates may include name, description and group tags. Omit
   `modules` and `version`. Archive obsolete sealed versions. Changing the
   mode, a sealed module or its version requires a new definition and slug.

The older `PUT /benchmarks/admin/benchmarks/{id}/lock` toggles a reversible
lock. Only a seal creates a permanent definition and freezes the catalog.
Treat a slug collision (`409`) as a reason to verify ownership and identity.
A service account cannot adopt another account's definitions.

For a YAML template use `GET /benchmarks/admin/benchmarks/{id}/export` and
`POST /benchmarks/admin/benchmarks/import` with a multipart `file`.
The YAML module key is `params`, while the JSON API uses `params_json`.
The mode is preserved, but the new definition must be previewed and sealed.
Protect exports as secrets when a module has credentials.

## Submit and follow one execution

`POST /submissions/preflight` accepts `endpoint_url`, `model` and `api_key`.
Check `ok` and `checks[]` even on HTTP 200.

For each intended measurement, save a fresh random key and keep the request
stable across retries and client restarts. Authenticate as the same account.

1. Check `GET /submissions/idempotency`. A supporting server returns
   `200 {"supported":true}` with `Cache-Control: no-store`. This only checks
   capability. It never looks up a submission.
2. Use `PUT /submissions/benchmarks/{slug}/submit` with one
   `Idempotency-Key` header containing 1–128 visible ASCII characters without
   spaces. Include the endpoint inputs and `extra_params` from the reviewed
   definition. Choose a random identifier such as a UUID. Keep credentials
   out of the key.
3. If the response is lost, repeat the same PUT with the original key and
   body. Matching retries return the original `202` receipt, including
   `status: "queued"` and the frozen digests, even after completion or
   archival. Read `GET /submissions/{id}` for the current status.
4. Reusing a key with a different slug or different validated inputs gives
   `409`. This includes changes to the endpoint credential, BFCL grid, hardware,
   descriptions and source link. JSON object key order is immaterial. Each
   account has its own key space. Use a new key for an intentional new run.

`POST` on the same path accepts the same optional key. An unkeyed POST creates
a separate submission each time. Older servers may ignore the header on POST.
HTTP 503 from the capability endpoint can indicate a pending database
migration. Pause submission and check `/health` and `alembic current`.
During a rolling upgrade, a keyed PUT that reaches an old replica can return
`404` or `405`. Keep the original key and retry PUT once all replicas support
it. Never fall back to POST after an ambiguous PUT.

### Definition pins

| Field in `extra_params` | Value |
|---|---|
| `expected_benchmark_id` | Definition `id` |
| `expected_benchmark_config_hash` | Short `config_hash` used by native leaderboards |
| `expected_benchmark_digest` | Full `sealed_digest` for a sealed definition |
| `expected_measurement_only` | The reviewed boolean mode |
| `expected_dataset_sha256` | Optional full 64-character digest when pinning a single verifiable build or frozen dataset |
| `bfcl_concurrency_grid` | Optional array such as `[1,3,8]` for a standalone BFCL benchmark. Use 2–16 strictly increasing integers from 1 to 128 within the server limit and total time budget. Omitting this override keeps the benchmark’s own grid if one is configured. |

Choose at most one concurrency mechanism. A single `concurrency_override` or
a `module_concurrency_overrides` map keyed by module name can override a fixed
setting where supported. The latter affects all occurrences with that name.
A scan cannot take a simultaneous fixed override.

Use the actual hardware allocation in `cards_per_machine`, `machine_count`
and `card_type` for card-normalized legacy throughput. Optional
`description_summary`, `description_detail`, `contributor` and an HTTP(S)
`source_url` (up to 500 characters) help users trace the submission.

| Response | Action |
|---|---|
| `202` | Save the submission ID and returned digests. Poll `GET /submissions/{id}`. |
| `404` or `409` | Check for an inactive definition, a changed pin, an unsealed measurement-only definition, implementation drift or a dataset conflict. Review before submitting again. |
| `422` | Check the key, request, allowed concurrency and scan budget. |
| `429` or `503` | Wait for available submission quota or the end of a deployment pause. Service accounts are exempt from the per-user quota. |
| Connection lost | Repeat a keyed PUT unchanged. For legacy unkeyed POST, inspect `GET /submissions/me` before considering another submission. |

The endpoint and benchmark inputs are recorded before enqueueing. Later
edits do not replace the saved module parameters. `POST /submissions/{id}/cancel`
is available to the owner or an admin while queued or running.

## Read the evidence

Read the detail after each attempt. Worker redelivery can change the
`attempt` value. Treat SSE progress as provisional and avoid merging points
from different attempts. Submission `status` is one of `queued`, `running`,
`done`, `failed`, `canceled`.

| Field | Meaning |
|---|---|
| `benchmark_digest` | Effective benchmark definition, including implementation identity. |
| `execution_digest` | Execution snapshot with resolved inputs, run references and overrides. |
| `measurement_digest` | Digest of the measurement manifest. It can exist before any values are collected. |
| `measurement_manifest` | Catalog and bindings captured at submission. Format 1 handles fixed points. Format 2 also includes grid or adaptive plans. |
| `runs[].id` | Run ID for joining to `measurement_manifest.bindings[].run_id`. Use `instance` and `benchmark_module_id` to distinguish repeated modules. |
| `runs[].params_json` | Stored parameters. Check `concurrency_override.effective` and point axes for overrides. Credentials can be redacted. |
| `runs[].measurement` | One module measurement for this attempt when recorded. Format 1 holds a `points` array, including a singleton for fixed concurrency. |
| `runs[].historical_evidence` | One-time mapped evidence from older results, with original keys, unmapped fields and possible unknown confirmation. |

For **measurement only**, ignore native scoring fields. `passed` and scores
are null, `metric_configs_json` is empty and the API omits `native_report`.
Completion describes the execution. Determine eligibility from the required
measurements and the evaluator's own rules.

Within a run, preserve point IDs in execution order, including repeated
concurrency values. Check `phase`, `status`, `reason` and `axes`. Readings
use `id`, optional `stat` and `dimensions`. Resolve units from the saved
catalog. Zero and false are valid. Null with a reason indicates an unavailable
observation. An unsupported reference falls outside the declared capabilities.
Use the catalog and the plan validators in the metric schema package.

- Video modules publish `e2e_latency` (mean, ms) over successful generations,
  `success_rate` (ratio) and `video.output_pixel_rate` (MPix/s, metric schema
  package 0.3.2). Pixel throughput uses the [whole generation window](../measurements.md#video-generation).
  Missing output coverage yields a null rate with `insufficient_coverage`.
  A failed point with `all_requests_failed` carries only `success_rate = 0`.
- For GuideLLM Auto (`perf_guidellm_sweep`), use
  `measurement.extension.final_confirmation_point_id` and `stop_reason`.
  A null ID leaves the search unconfirmed. An intermediate confirmation or a
  native report can refer to a different point. A confirmed point still needs
  evaluation against the applicable SLO. Changing the search SLO changes the
  measurement process and requires another execution. When present,
  `runs[].point_diagnostics` is keyed by the point ID as a string. Check the
  recorded seed, request count and truncation flag for that observation.
- For BFCL, compare `case_concurrency` with the binding's grid. The recorded
  prefix can include failures or timeouts. A missing tail has no observation.
  `ttft` can include reasoning, while `bfcl.answer_ttft` tracks answer start.
  Owners and administrators can fetch a saved archive with
  `GET /submissions/{id}/runs/{run_id}/artifacts` using their bearer token.
  A missing archive returns 404. Use the run ID from the submission response.
- `guidellm.tpot` follows GuideLLM's own convention. Distinct metric IDs can
  represent different populations or time windows. Convert units only for
  compatible definitions. Avoid deriving token rates by guessing from a
  legacy `tps` or `tpm` suffix.

## Compatibility and datasets

Native benchmarks still support scoring and redlines. Keep their stored
`score_total`, `passed`, run scores, `metrics_json` and `metric_configs_json`
for native presentation. A native `reported_point_id` comes from
`runs[].native_report`. Legacy `metrics_json` can contain nested groups such as
`c8` and presentation-only `*_tpm_card_norm` values. Use the one-time
[history conversion](../upgrading.md) for historical evidence.

All dataset routes below use the `/replay-datasets` prefix. A service account
can manage the profiles it created. See [replay datasets](../replay-datasets.md).

| Operation | Method and path |
|---|---|
| Preview draft filters or list common models and backends | `POST /probe` or `POST /values` |
| List or create profiles | `GET /profiles` or `POST /profiles` |
| Probe a saved profile or request a build | `POST /profiles/{id}/probe` or `POST /profiles/{id}/build` |
| Look up builds | `GET /profiles/{id}/builds` or `GET /builds/{build_row_id}` |
| Freeze a ready build of an owned profile | `POST /profiles/{id}/builds/{build_row_id}/freeze` |
| Retire identified definitions and release a matching sample | `POST /frozen/{name}/release` |
| Delete an unreferenced sample | `DELETE /frozen/{name}` |

Compare full build digests for execution pins. Legacy `dataset_sha256` display
values may be abbreviated. A release checks the sample's owner, profile,
build ID and digest. A conflicting reference or identity can return `409`.
