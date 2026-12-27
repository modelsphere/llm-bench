# LLM Benchmark Platform — Architecture

## Overview

A modular web platform for evaluating LLM services. Admins compose benchmarks
from test modules. Users submit endpoints to collect measurements or to
participate in a native leaderboard. See [the measurement workflow](measurements.md).

The system has two distinct layers:

```
bench/               platform/frontend/
  Module layer         Vue 3 SPA
  (pure Python,       (TypeScript,
  no deps)             Tailwind)

platform/backend/
  FastAPI + SQLAlchemy + Dramatiq
```

The `bench/` module layer is a library imported by the backend worker — it has no platform dependencies and can be run standalone.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | Vue 3, TypeScript, Tailwind CSS, Pinia, Vue Router, Axios |
| Backend | FastAPI, SQLAlchemy 2.x (async), Alembic, Pydantic |
| Database | PostgreSQL (async via asyncpg, sync via psycopg2) |
| Task Queue | Dramatiq + Redis |
| Auth | JWT (python-jose), bcrypt 4.x, Fernet encryption |
| Python | 3.12+ with `uv` for package management |

---

## Architecture

### Backend (`platform/backend/`)

```
app/
  api/          FastAPI routers (auth, modules, benchmarks, submissions, leaderboard)
  core/         Config (pydantic-settings), auth (JWT), security (Fernet)
  db/           SQLAlchemy 2.x models + async session dependency
  schemas/      Pydantic request/response models
  queue/        Dramatiq broker + job actors
alembic/versions/
  001_initial         Initial schema, card types and test_modules
  002–004             Profile ownership, timed datasets, frozen metric rules
  005–008             Execution snapshots, catalogs, measurements, point context
  009_measurement_only   Per-definition measurement mode
  010_history_v1      Historical evidence conversion
  011_submission_keys  Per-account benchmark submission retries
seed.py         Run after migrating: the first admin (from required env —
                there is no default password), the perf-suite-v1 benchmark
                (from benchmarks/perf-suite-v1.yaml), and optionally a
                `service` account for another platform (SERVICE_API_KEY).
```

**Selected API routes**

Authenticated calls accept a session JWT or API key unless specified.
Service accounts manage only their own saved benchmarks.

| Method | Path | Auth | Description |
|---|---|---|---|
| POST | `/auth/register` | — | Register new user |
| POST | `/auth/login` | — | Login, returns JWT |
| GET | `/auth/me` | Authenticated | Current user profile |
| GET | `/modules` | — | List all module descriptors |
| GET | `/modules/{name}` | — | Single module details |
| GET | `/benchmarks` | Authenticated | List active benchmarks |
| GET | `/benchmarks/{slug}` | Authenticated | Benchmark detail |
| POST | `/submissions/preflight` | Session or service | Check endpoint connectivity |
| GET | `/submissions/idempotency` | Authenticated | Check for keyed submission support |
| PUT | `/submissions/benchmarks/{slug}/submit` | Authenticated | Submit or recover a receipt with a required Idempotency-Key |
| POST | `/submissions/benchmarks/{slug}/submit` | Authenticated | Submit with an optional Idempotency-Key |
| POST | `/submissions/modules/{name}/submit` | Authenticated | Run a module with its defaults |
| GET | `/submissions/me` | Authenticated | User's submission history |
| GET | `/submissions/{id}` | Authenticated | Submission detail with runs |
| GET | `/submissions/{id}/logs` | Session query token | SSE stream of run events via Redis pub/sub |
| POST | `/submissions/{id}/cancel` | Authenticated | Cancel queued/running |
| GET | `/leaderboard/{slug}` | Authenticated | Ranked leaderboard for benchmark |
| POST | `/benchmarks/admin/benchmarks` | Admin or service | Create benchmark |
| GET | `/benchmarks/admin/benchmarks` | Admin or service | List managed benchmarks |
| PUT | `/benchmarks/admin/benchmarks/{id}` | Admin or service | Update benchmark |
| POST | `/benchmarks/admin/benchmarks/metric-preview` | Admin or service | Review the effective catalog |
| PUT | `/benchmarks/admin/benchmarks/{id}/seal` | Admin or service | Permanently fix the reviewed definition |
| GET | `/health` | — | Health check |

---

### Data Models

```
users
  id, email, username, password_hash, role (super_admin|admin|service|user), created_at

test_modules          ← synced from bench/modules/ on backend startup
  name (PK), display_name, description,
  params_schema_json (pydantic JSON schema),
  default_params_json, metrics_schema_json, version

benchmarks
  id, slug, name, description, version,
  status (draft|active|archived), config_hash, is_locked,
  measurement_only, sealed_digest, metric_catalog_json,
  group_tags (JSONB list of "Top/Mid/Low" paths — display grouping only),
  created_by_user_id → users.id, created_at

benchmark_modules     ← module instances within a benchmark
  id, benchmark_id → benchmarks.id,
  module_name → test_modules.name,
  params_json, weight, order_index, metric_configs_json, skip_if_prev_failed

submissions           ← a user's test run
  id, user_id → users.id,
  benchmark_id → benchmarks.id | NULL,
  module_name → test_modules.name | NULL,
  endpoint_url, endpoint_model,
  endpoint_api_key_enc (Fernet),
  extra_params (JSONB) — optional submission-level knobs,
                         e.g. {"concurrency_override": N}
  description_summary — optional one-liner (≤100 chars) by the submitter,
                        shown on the leaderboard + detail page
  description_detail  — optional markdown (≤5000 chars), rendered on the
                        submission detail page
  source_url          — optional http(s) link (≤500 chars) back to the system
                        that produced the submission; shown on the detail page
  status (queued|running|done|failed|canceled),
  benchmark_config_hash, execution_snapshot_json,
  idempotency_key_digest, idempotency_request_mac,
  run_attempts, prior_attempts_json,
  score_total, passed, error,
  started_at, finished_at, created_at

submission_runs       ← per-module execution within a submission
  id, submission_id → submissions.id,
  benchmark_module_id, module_name, params_json,
  status (pending|running|done|failed|skipped),
  measurement_json, point_context_json, historical_evidence,
  score, passed, metrics_json, metric_configs_json, error,
  artifact_path, started_at, finished_at
```

---

### Module Registry Sync (Startup Hook)

On every backend startup, the FastAPI lifespan hook imports `bench.modules.MODULE_REGISTRY` and upserts each entry into `test_modules`. This keeps the DB descriptors in sync with the latest module code without requiring a migration.

```
bench.modules.MODULE_REGISTRY
    → app/main.py lifespan
    → get_async_session
    → UPSERT INTO test_modules
```

---

### Auth Flow

1. An interactive login returns a JWT for the authenticated user.
2. Frontend stores JWT in `localStorage`
3. Axios interceptor attaches `Authorization: Bearer <token>` to every request
4. Backend `get_current_user` dependency decodes token, queries `users` table, returns `User` model
5. `require_admin` enforces admin-only endpoints; `require_service_or_admin` plus
   `ensure_can_manage` let a `service` account (another platform, e.g. LLM
   AutoTune) manage only the benchmarks it created
6. API keys stored in submissions are encrypted at rest with Fernet (`PLATFORM_SECRET_KEY`)

---

### Submission Flow

```
User submits benchmark
    → PUT or POST /submissions/benchmarks/{slug}/submit
    → If keyed, lock the caller/key pair and replay a matching receipt
    → FastAPI: verify definition, mode, pins and request limits
        → create queued Submission and one pending SubmissionRun per instance
        → freeze submission inputs with run IDs, then commit
    → Dramatiq: enqueue run_submission message
    → Worker: claim heartbeat and database attempt
        → validate frozen inputs and run modules sequentially
        → update each SubmissionRun with its status and available evidence
        → aggregate weighted scores only for native benchmarks
        → finish the submission and release the heartbeat
```

An ad-hoc single-module submission has `benchmark_id=NULL`. The API creates
a pending run using the module defaults. To customize module parameters beyond
supported concurrency overrides, create a benchmark.

**Extra params (`extra_params`).** This JSONB object supports expected
benchmark and dataset identifiers, as described in the
[API contract](api/for-autotune.md). Choose at most one concurrency mechanism.

- `concurrency_override` — a single integer for every supported module.
  `supports_concurrency_override` reflects each module's schema, including
  aliases such as OpenCompass's `max_workers`. The API clamps values to
  `[1, MAX_ALLOWED_CONCURRENCY]` (default upper limit 128). Applying an
  override also accounts for each module's own limits and validation rules.
  Benchmark submissions capture the effective inputs before enqueueing.
  Check the run's `concurrency_override.effective` and point axes.
- `module_concurrency_overrides` — a `{module_name: int}` map. Omitted
  modules keep their configured concurrency. The same limits apply to each
  occurrence of a matching module. Unknown names return HTTP 400.
- `bfcl_concurrency_grid` — 2–16 increasing, distinct integer levels in
  1–128, subject to the server's limit and the total execution budget.
  Only a benchmark containing one `bfcl_v4` module supports this option.
  Omitting the submission grid keeps the module's `concurrency_grid`.
  For a single fixed point, use a benchmark without a configured grid.
  A fixed override cannot also be applied to a BFCL scan.

**Card-normalized TPM.** For supported legacy throughput metrics,
`app/core/card_normalize.py` uses native TPM when available. It has explicit
TPS fallbacks, scaled by 60, for selected keys. These conversions apply only
to those keys. Different metrics can use different time windows or token
populations. Consult the metric catalog before comparing readings.

The worker scales these display values by the module's `card_norm_baseline`
divided by `cards_per_machine × machine_count`, or by 1 for incomplete
hardware information. The resulting `*_tpm_card_norm` values have no effect
on scoring or redlines.

**Descriptions (`description_summary` / `description_detail`).** The submit body
also carries two optional, submitter-authored description fields for the service
under test and the optimizations behind the run:

- `description_summary` — one line, capped at 100 characters (code points, so
  the cap is the same for ASCII and CJK). Shown in the leaderboard's "Summary"
  column and in the submission-detail header.
- `description_detail` — markdown, capped at 5000 characters. Rendered on the
  submission detail page. Rendering goes through `marked` + DOMPurify
  (`frontend/src/utils/markdown.ts`) — sanitization is mandatory, since details
  are shown to other users on public submission pages.

Both are trimmed on the backend and stored as NULL when blank; the caps live as
constants in the submission schema module and are mirrored by `maxlength`
attributes on the submit forms.

**Provenance (`source_url`).** The submit body also takes one optional URL
pointing back at the system that generated the submission — for programmatic
submitters (e.g. LLM AutoTune) this is the run page holding the engine config
and the search behind the numbers. Without it, a leaderboard row is three ids
and a score, with no way back to what produced them.

The value is deliberately **opaque**: the platform validates only that it starts
with `http://` or `https://` and fits the 500-char cap (422 otherwise, since it
is rendered as a link), and never parses, normalizes or rewrites it. That is
what keeps the field useful to any submitter rather than to one integration.
Absent and empty both mean "no link" and neither is an error.

It shows up as a "Source" link in the submission-detail header.

---

### Worker Resilience

Long-running benchmark modules (especially `perf_guidellm`) can OOM, segfault in native dependencies, or otherwise terminate the worker abruptly. The platform isolates these failures so a single bad task never takes down the queue.

**Process isolation.** Dramatiq runs as `--processes P --threads T` (defaults: `WORKER_PROCESSES=4`, `WORKER_THREADS=1` — one task per OS process). A fatal failure kills only its own process; the dramatiq master respawns it automatically within seconds. Both knobs are configurable via Helm (`app.worker.processes`, `app.worker.threads`) and env vars (`WORKER_PROCESSES`, `WORKER_THREADS`).

**Heartbeat and recovery.** A worker claims `worker:submission:<id>` in Redis for 60 seconds. Another delivery that finds a live heartbeat goes back to the delay queue for 61 seconds. That preserves the recovery message if the first process has just died. Deferral consumes no database attempt. Every 20 seconds the owner restores its heartbeat after Redis data loss or refreshes its existing key. An older process cannot overwrite or delete a replacement worker’s heartbeat.

Every 30 seconds the backend reaper checks `RUNNING` submissions older than 90 seconds. Two consecutive heartbeat misses give a healthy owner time to restore its key after a Redis restart. The reaper locks the submission and checks its status, attempt number and start time again before revoking ownership. A duplicate delivery that reaches the database while an attempt owns the row leaves that attempt intact.

**Lost submission receipts.** For a keyed submission, PostgreSQL serializes
requests for the same caller and key with a transaction-scoped advisory lock.
A partial unique index protects the mapping. LLMBench stores a caller-scoped
key digest and an HMAC of the validated request, including the slug and
credential. The transaction commits this identity with the execution snapshot.
A matching retry returns the acceptance receipt before checking the current
definition, quota or deployment pause. It skips dispatch. See the
[AutoTune API guide](api/for-autotune.md#submit-and-follow-one-execution).

**Lost queue messages.** PostgreSQL commits the `QUEUED` row before broker dispatch. The client receives the submission ID even if Redis is temporarily unavailable. Each producer reserves a 90-second `queued:submission:<id>` marker with a unique token. Only that producer can persist the marker after a successful send. A fast worker can remove it immediately after claiming the submission. For old queued rows missing a marker, one API replica claims the marker, checks the row again and submits a replacement message.

**Retry and evidence.** The worker records Python exceptions in a fresh transaction. The reaper handles hard process exits. Both use the same submission transition under a row lock. While attempts remain, the transition archives the interrupted attempt of a snapshotted benchmark, clears result fields and returns the submission to `QUEUED` in one commit. It preserves frozen inputs and run IDs. A delayed log flush checks the attempt number. Reaching the limit produces `FAILED` and closes unfinished runs. A measurement failure, a rejected snapshot or a canceled submission stays terminal on duplicate delivery. During an upgrade, matching legacy worker-crash messages can still recover their old interrupted submissions.

**Cancellation.** A watcher polls the status and attempt through a separate short session. It signals the module to stop after cancellation or takeover. Cancellation immediately closes unfinished runs and invalidates BFCL scans. Diagnostic observations can arrive late, but a canceled module cannot pass. See `tests/test_deploy_skew.py` and `tests/test_rerun_recovery.py` for integration tests.

---

### Frontend (`platform/frontend/src/`)

```
api/client.ts     Axios instance + JWT interceptor + all typed API calls
stores/
  auth.ts         Pinia: token, user, login, logout, fetchMe
  benchmarks.ts   Pinia: benchmarks list, modules list, leaderboard
  submissions.ts  Pinia: submission polling
router/index.ts   Vue Router with auth guard + admin guard
views/
  Login.vue, Register.vue
  BenchmarkList.vue       Active benchmarks card grid
  BenchmarkDetail.vue     Benchmark info + leaderboard
  BenchmarkSubmit.vue     Submit endpoint for a benchmark
  ModuleSubmit.vue        Ad-hoc single module run
  SubmissionDetail.vue    Polling, attempt identity and per-run evidence
  MySubmissions.vue      User's submission history
  admin/BenchmarkList.vue Admin benchmark table
  admin/BenchmarkEditor.vue  Create/edit benchmark with module builder
components/
  LeaderboardTable.vue   Sortable ranked table
  MetricCatalogPanel.vue  Catalog preview and sealed capabilities
  MeasurementPoints.vue  Fixed, scanned and historical points
  ReadingTable.vue       Values, units, statistics and missing reasons
  ModuleParameters.vue   Effective or stored parameters with secrets masked
  MetricCard.vue         Native score + pass/fail display
  ModuleParamForm.vue    Dynamic form from JSON schema
  SubmissionCharts.vue   Score + latency bar charts (Chart.js)
```

**Navigation guards:**
- Routes with `meta: { auth: true }` → redirect to `/login` if unauthenticated
- Routes with `meta: { admin: true }` → redirect to `/benchmarks` if non-admin

**Submission streaming.** While queued or running, `SubmissionDetail.vue`
shows provisional progress from `GET /submissions/{id}/logs` via SSE.
Polling `GET /submissions/{id}` every three seconds supplies the stored
attempt, status and evidence. A completion event requests a fresh read.
A new attempt clears prior live progress. Only completed native submissions
show score charts.

---

## Key Design Decisions

### 1. Benchmark definitions and execution snapshots

A sealed definition fixes modules, effective defaults, version and the metric
catalog captured at publication. Older seals can lack a catalog. The API
freezes execution inputs before enqueueing a benchmark submission. Accepted
concurrency overrides or a standalone BFCL grid belong to that submission.
The worker validates its implementation and frozen inputs. Each occurrence of
a module has a separate run ID, linked to the measurement plan by the manifest.
See the [API contract](api/for-autotune.md) for result identity and point semantics.

### 2. Bench module layer is a pure library

`bench/modules/` has zero platform dependencies. It can be unit-tested in isolation (`pytest tests/modules/`), run standalone, and is imported as a library by the Dramatiq worker. Register new modules and their [measurement producers](../packages/metric-schema/README.md) and roll out compatible API and worker images together.

### 3. Async everywhere on the hot path

FastAPI uses `asyncpg` + SQLAlchemy 2.x async throughout. The Dramatiq worker uses a separate synchronous SQLAlchemy session since Dramatiq actors run in-process threads, not async tasks.

### 4. JSONB for all flexible params

`params_schema_json`, `params_json`, `metrics_json` are all `JSONB`. PostgreSQL JSONB is indexed and allows partial updates without schema migrations. Schemas are stored as pydantic JSON schema dicts — the same format used to generate the frontend's dynamic `ModuleParamForm`.

### 5. SQLAlchemy Enum `values_callable`

Python `enum.Enum` members are `ADMIN`/`USER` but PostgreSQL stores lowercase `"admin"`/`"user"`. All `Enum` columns use `values_callable=lambda cls: [e.value for e in cls]` so SQLAlchemy writes and reads the lowercase string values.

### 6. Weighted score aggregation

The native editor requires weights to sum to 1.0. Native scoring uses
`score_total = Σ(module_score × module_weight) / Σ(weights)`. A skipped
module contributes no weight and prevents the submission from passing. Some
formulas allow scores above 1. In measurement-only mode LLMBench stores observations
without native scores, redlines, skip chains or a leaderboard entry.

### 7. Fernet encryption for API keys

`PLATFORM_SECRET_KEY` (32-byte Fernet key) encrypts API keys before storing in `submissions.endpoint_api_key_enc`. Decryption happens only inside the Dramatiq worker process at runtime.

### 8. Replay streams its dataset — memory is bounded by concurrency, not dataset size

The replay datasets are production traffic captures: multi-GB JSONL files (2.6 GB is not unusual) of requests carrying 80k–170k-token prompts. Loading one into RAM OOM-killed workers. The amplifier was record retention — each record held the payload three times over (`request_body` raw string + `request_json` parsed + `raw_payload`, the original log dict that re-contains both) and parsed JSON costs roughly 3–5× its serialized size, so a 2.6 GB file went 8–15 GB resident. Worker pods run several Dramatiq processes (see *Worker Resilience*), so a handful of colocated replay submissions share one container's memory limit and blow it together.

Three properties keep it bounded:

**Lean loading.** The replay run path loads records without the parsed `request_json` / `raw_payload` fields, keeping only the raw request body. Every consumer that needs the parsed form already falls back to re-parsing the body on demand, so this trades a little CPU for a large cut in resident memory. The standalone replay CLI keeps the full load.

**Streaming dispatch.** The batch is *planned* without being loaded — a sizing pass yields a record count plus a factory that returns a fresh lazy iterator (callers needing a second pass simply ask for another). Requests are then dispatched through a **bounded in-flight window** — a small multiple of `concurrency` — topped up as futures complete, so each finished request's record becomes garbage immediately. **Peak memory is O(window), not O(dataset)**: the dataset never has to fit in RAM. Results are kept as one small dict per position, with an empty dict meaning "never dispatched" — the contract the aggregator uses to split attempted from not-started when a time budget cuts the batch short.

**A response-size ceiling.** Each request buffers its streamed SSE events before processing them, so one non-terminating generation could grow that buffer without bound. An absolute cap applies even when no per-request generation cap is configured; tripping it stops reading (closing the stream also aborts the request server-side) and marks the request as capped.

Tuning knobs are env vars read at import time (`REPLAY_*`) — like the rest of the replay module's settings, they must be set on the worker and the worker restarted; mutating `os.environ` at run time has no effect.

**Why streaming is safe on slow storage.** The datasets often live on a network filesystem that can stall for seconds (see `docs/deploying.md`), so it is worth being explicit about the I/O tradeoff:

- Both the sizing pass and the replay pass are **large sequential reads** — the access pattern a network FS or spinning disk handles best. Streaming introduces no random I/O, no re-seeking, and no re-reading of records.
- Sizing costs **one extra full pass** on the uncapped path (the capped path always needed it). That pass reads in binary with a large buffer and only counts lines — it never decodes UTF-8 or parses JSON — and it warms the page cache for the pass that follows.
- The batch is **LLM-bound, not disk-bound.** Requests take seconds each at single-digit concurrency, so records are consumed far more slowly than any disk can supply them. Streaming spreads the same total I/O across the run instead of front-loading it into a startup spike, which is if anything gentler on shared storage.
- The one real behavioural change: **an FS stall now lands mid-run**, on the dispatch loop, instead of at startup. That loop also polls cancellation and the time budget, so a long stall delays those checks. The in-flight window is the buffer against this — the pool keeps working through a stall for as long as it has queued records, which is exactly why the window defaults to a *multiple* of concurrency rather than to concurrency itself. Shrink it only with that tradeoff in mind.

### 9. Replay datasets can roll — but a run is always pinned to one build

A replay dataset can be a fixed file, or a benchmark can follow a **collection
profile**: a named, continuously-rebuilt dataset assembled from live gateway
traffic. The traffic comes from a log source (`app/datasets/sources.py`): the
hourly files the gateway's bodylog listener writes (the default), or a
VictoriaLogs store the same records were shipped to. Both yield identical
records, so the rest of the pipeline does not know which one it is reading.

```
bodylog files / VictoriaLogs ──windowed, streamed──▶ dataset-builder pod
                                                       │ convert + sample
                     datasets PVC (RWX)  ◀─────────────┘ atomic publish
                       replay/auto/<profile>/latest.json  ← pointer
                                          builds/<id>.jsonl
         postgres ◀── profiles + build history ── admin "Replay Datasets" page
```

**The pointer file is the source of truth; the database is a mirror.** That is
what keeps `bench/` a pure library: `bench/replay_test/dataset_feed.py` resolves
a profile by reading one small JSON file, so the worker, the standalone CLI and
an operator with `cat` all agree on which build is current. The DB rows
(`replay_dataset_profiles`, `replay_dataset_builds`) hold collection *policy* and
history, and a benchmark still runs when they are mid-migration.

**Publishing is atomic in both steps.** The dataset is staged on the same
filesystem, fsync'd, and `os.replace`d into `builds/`; only then is a new pointer
fsync'd and `os.replace`d onto `latest.json`. A reader sees the old build or the
new one — never a partial file, never a pointer to a dataset that isn't fully on
disk.

**A benchmark submission selects the build before enqueueing.**
`freeze_submission` resolves the current profile pointer and records the
build ID, filename, size and content digest in the execution snapshot.
`_resolve_dataset_feed` in the worker opens that saved build when the module
starts. A later publication cannot replace the requested data. The worker
creates a pin, verifies the uncompressed content digest, rewrites
`dataset_path` and records the provenance in
`run.params_json['dataset_resolved']`. Missing input, a failed pin or a
content mismatch stops that execution. A managed frozen dataset also has
its digest verified before use.

The pin is a **hard link** into `pins/`, and the run reads from that path. A
replay can run for hours, and retention deleting `builds/<id>.jsonl` between two
of its re-opens would fail a healthy benchmark. Retention already avoids that by
policy (an age floor, a keep count, a query for in-flight pins) but policy is
configurable; a link makes it structural, since unlink drops one name and the
inode survives while the pin exists. It is a link and **not a copy** on purpose —
datasets are 0.25–3GB and several replays share a worker pod, so copying would
multiply both the volume's read I/O and the pod's ephemeral disk for no added
safety. The pin is released as soon as its own module finishes (not at the end
of the submission — a later module can run for many more hours), and a sweeper
mirroring `_sweep_stale_output_dirs` collects pins left by a worker that died.
Note a pin's age comes from its filename: hard links share inode timestamps, so
`st_mtime` there is when the *dataset* was written, not when the pin was taken.

**A bad collection never displaces a good dataset.** Publication is gated on a
minimum record count, a minimum number of non-empty input-length buckets, and a
full re-read of the staged file through the real replay loader. A failure leaves
the previous pointer untouched.

**Bounded everywhere.** The window is split into sub-windows and each is
reservoir-sampled to a quota (shortfall carried forward), so memory is O(one
slice) and the network is O(sample). The collector checks free space before
starting. After publication it reads queued and running submissions in one
query, combining snapshot references and per-run provenance. It protects
these builds in addition to the current and previous pointers, the newest N
builds and the minimum retention age. Unknown pins cause cleanup to be skipped.
See [rolling storage](replay-datasets.md#7-submit-and-trace-the-result).

**Staleness warns, it does not block.** A build older than the profile's
`max_age_hours` still runs; the worker logs a warning, the run records
`stale: true`, and the admin page shows the profile amber. Availability was the
deliberate choice — the mitigation is provenance and visibility, not refusal.
The submission API rejects a profile without a verifiable build before
queueing the job.

Collected records carry the request and `resp_meta.usage`; response bodies are
dropped and credential headers stripped, so continuously mirroring production
traffic onto a shared volume doesn't also accumulate production secrets.

**Datasets are stored gzipped** (`.jsonl.gz`), which measured 3.3-3.6x on real
collected builds — the difference between a rolling feed sitting comfortably on
the shared volume and crowding out the curated datasets already there. Readers
dispatch on the extension (`bench/replay_test/jsonl_io.py`), so a `.jsonl` and a
`.jsonl.gz` are interchangeable everywhere and existing datasets keep working
untouched. Decompression lands twice per run — the sizing pass and the streaming
dispatch — at roughly 3.5s per 500MB, which is noise beside an LLM-bound batch.
gzip rather than zstd because it is in the standard library and therefore works
in every image, on the dev box, and in a bare checkout with nothing to install.

Two sharp edges the layout has to respect, both of which had a bug caught by a
test: a staged build is named `<id>.jsonl.gz.part` and published by *rename*, so
the staging name must resolve to the same codec as its final name; and build ids
must be recovered with a double-suffix strip, since `Path.stem` on
`b1.jsonl.gz` yields `b1.jsonl` and would make every retention comparison miss.

**Which dataset a run replayed is a metric, not just a param.** The worker stamps
`dataset_id` and `dataset_sha256` (string, display-only) onto the run's metrics
from the same provenance block it pinned, so the two can never disagree. With a
rolling dataset this is the difference between comparable and incomparable
numbers: two submissions started minutes apart can legitimately have replayed
different builds, and the metrics view is where people actually compare runs.

Defaults keep every existing benchmark byte-identical: `dataset_source` defaults
to `fixed`, and a benchmark saved before this feature has none of the new keys.

---

### 10. Benchmark grouping is a frontend concern

The benchmarks page groups cards by `Benchmark.group_tags`, a flat list of
`Top/Mid/Low` paths (1–3 levels, top-down: a lower level cannot exist
without the ones above it). The backend only stores and validates the string
shape (`normalize_group_tags`); it has no group entity, no hierarchy, and the
field is deliberately outside the config hash and editable while locked. The
tree, the "Not grouped" bucket, and the cards / list / flat view toggle are
all built client-side (`utils/groupTags.ts`). A benchmark with several tags
appears under each group. Pitfall: tag matching is case-sensitive, so
"LLM" and "llm" are two groups — the editor autocompletes from tags already
in use to keep spellings converging.

Because there is no group entity, editing the grouping *as a whole* is a
cross-benchmark operation: renaming a group means rewriting that path prefix on
every benchmark carrying it. That is what the admin benchmarks page's "Groups"
tab does — it edits a client-side draft of every benchmark's tag list (tree on
the left, tick-box membership on the right) and saves the rows that changed
through one transactional endpoint, so a rename can never be half-applied and
split one group in two. Consequence worth knowing: a group created there with
no benchmarks in it has nowhere to be stored and disappears on save (the tab
says so before you save).

## Project Layout

```
llm-bench/
  bench/
    modules/             MODULE_REGISTRY and module implementations
    tests/               The test implementations the modules drive
                         (functional/ → the functional_acceptance 10+46
                          checks; see docs/functional-acceptance-checks.md)
    replay_test/         Replay dataset tooling: conversion, the rolling feed
    examples/            Tiny datasets the modules default to
  benchmarks/
    perf-suite-v1.yaml   Benchmark definition (5 modules, weights, defaults)
  platform/
    backend/
      app/
        api/              FastAPI routers
        core/             config, auth, security
        db/               models, session
        schemas/          Pydantic models
        queue/            Dramatiq broker + jobs + heartbeat middleware
        core/reaper.py    Async crashed-worker reaper
      alembic/versions/   Migrations
      docker-compose.yml  postgres + redis for local development
      Dockerfile
    frontend/
      src/
        api/              Axios client
        stores/           Pinia stores
        router/           Vue Router
        views/            Page components
        components/       Shared components
      vite.config.ts      Proxy to backend
```

---

## Development Workflow

See [platform/README.md](../platform/README.md): Postgres and Redis in Docker,
`seed.py` with your own admin credentials, then `python dev.py`.

---

## CLI (`platform/cli.py`)

For the local development setup, run these commands from the repository root.
The platform listens on port 8090 and the mock model listens on port 8001.

```bash
export LLMBENCH_API=http://localhost:8090
python platform/cli.py login --email "$ADMIN_EMAIL"
python platform/cli.py benchmarks
python platform/cli.py modules
python platform/cli.py submit --benchmark perf-suite-v1 --url http://localhost:8001/v1 --model mock
python platform/cli.py tail 1  # use the ID returned by submit
python platform/cli.py whoami
python platform/cli.py logout
```

See the [CLI guide](../platform/README.md#command-line-client) for the Compose
default, token file, benchmark pins and concurrency options.
