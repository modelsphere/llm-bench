# Rolling replay datasets

The `replay` module replays captured requests against an endpoint. Its dataset
is either a **fixed file** or a **collection profile**: a named dataset rebuilt
from live gateway traffic, so a benchmark keeps measuring against what the
service is actually asked this week. Every run records which build it replayed
(`dataset_id`, `dataset_sha256` in its metrics), so two scores can always be
checked for comparability.

This page is the end-to-end recipe: where the traffic comes from, creating a
profile, rebuilding it on demand, reading back what was collected, pointing a
benchmark at it, and tracing a score to the bytes behind it.

## Where the traffic comes from

A profile names a **source**:

| `source_type` | `source_url` | What it reads |
|---|---|---|
| `bodylog_files` (default) | `file:///data/bodylog` | Hourly JSONL files of captured gateway traffic, one request per line (format below): `<dir>/YYYY-MM-DD/HH.jsonl`, finished days rolled into `<dir>/YYYY-MM-DD.tar.gz`. The modelsphere gateway's bodylog listener writes exactly this, deployed with the `bodylog` chart from [`modelsphere/helm-charts`](https://github.com/modelsphere/helm-charts); anything else that writes the same lines works too. |
| `victorialogs` | `http://victorialogs:9428` | A VictoriaLogs store the same records were shipped to, queried with LogsQL. Allows `extra_logsql` filters. |

Both produce identical records, so moving a profile between them changes
nothing about the dataset it builds.

**One line of a bodylog file.** A line needs `ts` and `req_body`, and — with
a profile's default filters (`statuses: ["200"]`, `uris: ["/v1/chat/completions"]`)
— `status` and `uri` too. The rest feed the other filters and the size repairs.
Fields the collector does not know are ignored.

```json
{"ts": "2026-01-01T13:05:09Z",
 "uri": "/v1/chat/completions",
 "status": 200,
 "peer": "198.51.100.20:8052",
 "forwarded_to": "http://198.51.100.20:8052",
 "req_body": "{\"model\":\"my-model\",\"stream\":true,\"messages\":[...]}",
 "req_body_truncated": false,
 "resp_meta": {"model": "my-model", "usage": {"prompt_tokens": 812}}}
```

| field | used for |
|---|---|
| `ts` | picking the lines inside the collection window (ISO 8601; no zone = UTC) |
| `req_body` | the request, as the JSON **string** the client sent; it must have `messages` |
| `status`, `uri` | the `statuses` / `uris` filters; a 4xx is dropped when cleaning |
| `forwarded_to`, `peer` | the `forwarded_to` filter (either form, with or without scheme) |
| `req_body_truncated` | a truncated capture is never replayed |
| `resp_meta.model`, `resp_meta.usage.prompt_tokens` | the `models` filter (falls back to `req_body`'s model); the size budget |

**Files, in a cluster.** The collector pod mounts the listener's directory
read-only (`datasetBuilder.bodylog` in the chart). The listener's volume is
ReadWriteOnce, so the collector runs on the listener's node — set
`datasetBuilder.bodylog.nodeSelector`, and reuse the listener's `hostPath` or
claim. Set `datasetBuilder.bodylog.fileTimezone` to the listener's own
`timezone` value: it names its hourly files in that zone.

**Model names.** The raw bodylog line carries the model in the response
metadata and the request body, not at the top level; the file source looks in
all of those, so a `models` filter means the same thing for both sources.

Every payload below was checked against the running app's OpenAPI schema. When
in doubt, `GET /api/openapi.json` is the ground truth — this file is a guide,
not the contract.

---

## 0. Auth

Admins manage every profile. A **service account**, which is how another
platform such as LLM AutoTune signs in, reads every profile and build,
triggers builds, and creates profiles of its own: it edits, probes and deletes
only the ones it created, as with benchmarks. It can also freeze ready
builds of its own profiles. Downloads and imports require an administrator.

```bash
API=http://localhost:8080/api          # through the frontend; see the README

# (a) a personal or service API key — best for scripts; it carries its owner's
#     role and does not expire like a login token
AUTH="Authorization: Bearer $LLMBENCH_API_KEY"

# (b) a login token
TOKEN=$(curl -s -X POST "$API/auth/login" \
          -H 'Content-Type: application/json' \
          -d "{\"email\":\"$ADMIN_EMAIL\",\"password\":\"$ADMIN_PASSWORD\"}" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["access_token"])')
AUTH="Authorization: Bearer $TOKEN"
```

---

## 1. Create a manual-only profile

`schedule_interval_hours: 0` is what makes it externally driven: the collector
never builds it on a tick, only when step 3 asks.

> Do **not** use `enabled: false` for this. That turns the profile off
> entirely — manual builds included.

```bash
curl -s -X POST "$API/replay-datasets/profiles" -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{
  "name": "glm5-ondemand",
  "display_name": "GLM-5 on demand",
  "source_type": "bodylog_files",
  "source_url": "file:///data/bodylog",

  "models": ["glm-5"],
  "forwarded_to": ["http://198.51.100.20:8052"],
  "statuses": ["200"],

  "window_hours": 24,
  "window_timezone": "UTC",
  "sample_size": 2000,
  "clean": true,
  "max_model_len": 262144,

  "schedule_interval_hours": 0
}'
```

`name` must be a lowercase slug — it names a directory on the datasets volume
and **cannot be changed later**. Response is the full profile; keep `id`.

Everything else has a default (`subwindow_minutes` 60, `oversample_factor` 3.0,
`max_carry_multiple` 4, `min_records` 100, `keep_builds` 7, `compress` true, …).
Only `name`, `display_name` and `source_url` are required; `source_type`
defaults to `bodylog_files`. A mismatched pair (an `http://` URL for the file
source, `extra_logsql` without VictoriaLogs) is refused with a 422 that says
which.

Filter semantics worth knowing:

- Values are matched **exactly** on their field. Several values in one list are
  OR-ed; different fields are AND-ed.
- `forwarded_to` is how you pin the dataset to a single backend. It matches
  the record's `forwarded_to` (set when an upstream router reports the real
  backend) or its `peer`, with or without a scheme. A host without a port
  (`198.51.100.20`) matches every port on that host.
- On VictoriaLogs, filter on fields, never on `_msg`: `_msg:glm-5` is a token
  match that also hits `glm-5.2`. The profile's filters always compile to exact
  field matches; `extra_logsql` is where that mistake could come back.

Sizing the sample (why a build can come back smaller than you expect):

The collector time-stratifies the window into `subwindow_minutes` slices and
keeps a **base quota** of `ceil(sample_size / n_slices)` per slice. A quiet
slice's shortfall carries forward, but a single slice keeps at most
`base_quota × max_carry_multiple`. **For traffic concentrated in a few slices
(a daily burst), that product — not `sample_size` — is the real ceiling.**
Example: a model whose traffic sits in 3 hours of a 48h window at
`sample_size=2000` has `base_quota = ⌈2000/48⌉ = 42`, so 3 busy slices cap the
build at `3 × (42 × 4) ≈ 513` records however high `sample_size` is set. To
capture a bursty model fully, raise `max_carry_multiple`, or widen
`subwindow_minutes` (fewer, larger slices → bigger `base_quota`). The admin
editor shows the derived per-slice cap live so this is no longer implicit.

## 2. Check the filters match something (optional, recommended)

```bash
curl -s -X POST "$API/replay-datasets/profiles/$ID/probe" -H "$AUTH" \
  -H 'Content-Type: application/json' -d '{"hours": 1}'
```

```json
{ "matched": 951,
  "query": "bodylog files under /data/bodylog (UTC) [...] models=['glm-5'] ...",
  "sample_fields": ["req_body", "resp_meta", "status", "ts", "..."],
  "sample_prompt_tokens": 34632 }
```

`matched: 0` means the filters are wrong — a typo'd `forwarded_to` is the usual
cause, or, for files, a `fileTimezone` that does not match the listener's.
Cheaper to find here than as an empty build later. `error` is set instead when
the source cannot be read (directory not mounted, store rejected the query).
The file source scans every line in the window, so probe a short one.

In the admin page, **Test filters (last hour)** uses the source and filters
currently in the editor, including unsaved changes. Changing them clears the
result. This calls the draft endpoint below. The profile-specific endpoint
above always tests the saved profile. A separate call lists the values the
store has seen.

```bash
curl -s -X POST "$API/replay-datasets/probe" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"source_type": "victorialogs", "source_url": "http://victorialogs:9428",
       "models": ["glm-5"], "hours": 24}'

# the models seen in the last 24 h, most requests first; with "field": "forwarded_to"
# and a "models" filter, the backends serving one model (as host:port)
curl -s -X POST "$API/replay-datasets/values" -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"source_type": "victorialogs", "source_url": "http://victorialogs:9428",
       "field": "model", "hours": 24}'
# → {"values": [{"value": "glm-5", "count": 85211}, ...], "query": "...", "error": null}
```

## 3. Trigger a build

```bash
BUILD=$(curl -s -X POST "$API/replay-datasets/profiles/$ID/build" -H "$AUTH" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["build_row_id"])')
```

```json
{ "build_row_id": 42, "queue_depth": 0 }
```

- **409** — a build for this profile is already queued or running. One at a
  time per profile, by design.
- **503** — no collector is configured (`DATASET_BUILDER_URL` unset).
- **502** — the collector is unreachable or refused.

## 4. Poll until it finishes

A build takes minutes (it streams the window from the log store), so poll on
the order of 10–30s, not continuously.

```bash
curl -s "$API/replay-datasets/builds/$BUILD" -H "$AUTH"
```

```json
{ "id": 42, "build_id": "20260805T094230Z", "status": "ready",
  "trigger": "manual",
  "records": 2000, "size_bytes": 141_000_000,
  "sha256": "62c2021e7a6f9f948c674103cb15041606f6dffaae9cdca63345bb6545f9610a",
  "path": "/app/dataset/replay/auto/glm5-ondemand/builds/20260805T094230Z.jsonl.gz",
  "window_start": "2026-08-04T09:00:00+00:00",
  "window_end":   "2026-08-05T09:00:00+00:00",
  "progress": "published 2000 records (141.0MB) as 20260805T094230Z",
  "error": null,
  "stats_json": { "buckets": {...}, "drops": {...}, "summary": {...} },
  "started_at": "...", "finished_at": "..." }
```

`status` moves `pending → running → ready | failed`. `progress` carries the
collector's latest line while it runs. On `failed`, `error` says why — the
common ones are deliberate refusals: fewer than `min_records` collected, too
few input-length buckets, or not enough free space on the datasets volume. A
failed build leaves the previous one serving.

The admin page shows **Latest attempt** separately from **Current build**.
While a build is queued or running, it refreshes the status and open history
every ten seconds. After a failure, check the message, adjust the profile if
needed and choose **Rebuild now** to retry. Manual-only profiles must stay
enabled for this action.

## 5. Read what the benchmark will now replay

```bash
curl -s "$API/replay-datasets/profiles/$ID" -H "$AUTH"
```

The `current` block is read from the pointer file on the datasets volume — i.e.
what a run would actually resolve, not merely the newest row in the table:

```json
"current": {
  "build_id": "20260805T094230Z",
  "sha256": "62c2021e...5f9610a",
  "records": 2000,
  "bytes": 141000000,
  "path": "/app/dataset/replay/auto/glm5-ondemand/builds/20260805T094230Z.jsonl.gz",
  "built_at": "2026-08-05T09:43:12+00:00",
  "age_hours": 0.1,
  "stale": false,
  "window_start": "2026-08-04T09:00:00+00:00",
  "window_end": "2026-08-05T09:00:00+00:00",
  "buckets": {"<6K": 61, "6K-16K": 240, "16K-32K": 902, "32K-64K": 780, "...": 0},
  "summary": {
    "models": {"glm-5": 2000},
    "forwarded_to": {"http://198.51.100.20:8052": 2000},
    "prompt_tokens":     {"count": 2000, "min": 2994, "p50": 29334, "p90": 58062, "max": 63945, "mean": 31531},
    "completion_tokens": {"count": 2000, "min": 19, "p50": 144, "p90": 644, "max": 2602, "mean": 316},
    "total_prompt_tokens": 63062000, "total_cached_tokens": 57206000,
    "cache_hit_rate": 0.9071
  }
}
```

`current` is `null` when nothing has been published yet.

**About the hash.** It is SHA-256 over the dataset's **uncompressed** bytes,
accumulated as records are written. Builds are gzipped, so verifying by hand
needs the content, not the container:

```bash
gunzip -c <file>.jsonl.gz | sha256sum     # matches
sha256sum <file>.jsonl.gz                 # does NOT match
```

For benchmark submissions, LLMBench records the selected rolling build or
managed frozen dataset and checks the uncompressed content digest before
replay. If the content has changed, the worker fails the execution.
To require a particular dataset at submission, supply its full digest in
`extra_params.expected_dataset_sha256` when the benchmark has a single
verifiable dataset.

### Load reading

`current.load` says how loaded the profile's backend was over the week before
the build: **idle**, **moderate**, **busy**, or **unclear**. It is read from the
logs alone, before any benchmark, so it can decide what a tuning run should
measure (latency on a quiet backend, throughput on a busy one).

How it is read:

1. For every request in the week, the number of requests in flight while it
   ran, averaged over its lifetime. Requests are grouped on the nearest of the
   levels 1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 20, 24, 32, … (unit steps at the
   bottom, then 20–33 % apart, so each step changes the load enough to be read
   through the noise); the sparse top (levels with fewer than 300 requests) is
   folded into the highest level that has 300.
2. Busier moments do not carry the same requests as quiet ones, so raw latency
   would mix up "bigger requests" with "busier engine". Each request's latency
   is modelled as `slowdown(group) × size(request)`, with
   `size = a + b·uncached prompt + c·cached prompt + d·output tokens`, and both
   are fitted together over every request. `slowdown` is 1 for the least
   loaded group.
3. Between neighbouring groups, `e = 1 − ln(S₂/S₁) / ln(C₂/C₁)`: by Little's
   law, the share of the extra concurrency that became throughput. The
   **knee** is the first group where `e` falls below 0.5.
4. `w_log` is the share of requests in the knee group and above: below 0.10
   is idle, 0.50 and above is busy, moderate in between.

The fit is checked before it is believed. Two checks withhold the category
when they fail, which makes it `unclear` (`fitted_category` keeps what it would
have said): R² on log latency of at least 0.5, and the even-day and odd-day
halves of the week giving `w_log` at most 0.15 apart. Two more are shown as
notes: a leftover pattern by 6-hour block of the day (median residual beyond
±10 %), and a curve that crosses the knee more than once. A backend where
almost nothing ran concurrently (fewer than 10 % of requests with two or more
in flight) is idle without a curve.

```json
"load": {
  "status": "ok", "category": "moderate", "knee_group": 4, "w_log": 0.217,
  "requests": 203446, "c_typ": 2.0, "c_peak": 2.83, "window_hours": 168,
  "groups": [
    {"group": 1, "requests": 62502, "slowdown": 1.0, "raw_slowdown": 1.0, "e_into": null, "...": "..."},
    {"group": 4, "requests": 19124, "slowdown": 1.53, "raw_slowdown": 1.58, "e_into": 0.45, "...": "..."}
  ],
  "fit": {"r2_log": 0.85, "checks": {"r2": true, "no_drift_by_time_of_day": true,
                                     "halves_agree": true, "single_crossing": true},
          "hard_checks": ["r2", "halves_agree"], "...": "..."}
}
```

It costs one fields-only query over the week (timing and token counts, no
bodies) per build. A failed reading never fails the build; it is stored as
`{"status": "failed", "error": ...}`. On the `bodylog_files` source, which has
to parse whole records, the reading covers the build's own window instead of a
week. Builds made before the reading existed have no `load`.

### Timed slices (`layout: timed`)

A profile with `"layout": "timed"` builds a different kind of dataset, a
**timed slice**: instead of a fixed sample size of single requests spread over
the window (`"layout": "sampled"`), **every** request of one continuous slice
of it, in time order, so a replay can send them as production did and the
engine sees production's own load. `sample_size` is then the number of
requests in the slice; `subwindow_minutes` and `max_carry_multiple` do not
apply.

- **Which slice.** The builder reads the timing of every request in the
  profile's window (no bodies) and takes the run of `sample_size` consecutive
  requests whose median concurrency is closest to the backend's typical value
  (the load reading's `c_typ`), so the replay shows typical load, not a quiet
  night. A window with fewer requests is taken whole.
- **Sessions.** `session_field` names where the logs keep a session id, as a
  dotted field of the record (a request header, for instance
  `req_headers.x-session-id`). Without one, a request whose messages continue
  an earlier request's messages (that request's messages plus the answer, tool
  results and the next question) joins its session.
- **Idle gaps.** A stretch with nothing in flight longer than `max_idle_gap_s`
  (default 5) is shortened to it. Nothing runs during it, so no request's
  conditions change, and a quiet hour replays in minutes.

Each record carries a `timing` block:

```json
"timing": {"at_s": 41.207, "session": "c1f…", "turn": 3, "after": 17,
           "think_s": 2.4, "rt_s": 3.91, "ts": "2026-11-12T03:14:15.926+00:00"}
```

`at_s` is when to send it, from the start of the replay; `after` is the line
(0-based) of the earlier turn of its session it follows, and `think_s` how
long after that turn ended it is sent, on the replay's timeline: idle gaps are
shortened there as in `at_s`, or every cut stretch between two turns would come
back when the replay waits for it. `think_s_logged` is production's own value
(both null when the earlier turns were still running). A request whose logged image cannot be decoded (the capture cut its data
short) is kept with a small placeholder image in its place, because a missing
request is missing load; the sampled layout drops it as before.
`placeholder_images` counts them: such a request still arrives on time and in
its session, but its prefill is lighter than production's.

`current.timed` summarizes the build: requests, sessions,
`following_share`, `window_s` of traffic against `replay_s` of replay, the
slice chosen, and `missing_share`, the requests of the slice that are not in
the file (unreplayable bodies, truncated captures).

`current.timed.series` is the slice's load over time, for a figure, binned on
production's clock (`bin_s`, at most 120 bins from `start`): arrivals per bin
(`served`, and `put_back` for the rejected requests below), mean requests in
flight (`in_flight`, and `in_flight_served` for the served ones alone; the gap
is the load the gateway's limit kept off the backend), the idle stretches the
replay shortens (`idle`, `[from, to]` seconds from `start`, the 60 longest),
and `day`: the served requests of the profile's whole window, coarser, with
`slice` marking where the slice sits in it.

#### Rejected requests (`include_rejected`)

A timed dataset holds what one backend served. When the gateway's
concurrency limit rejects requests (429), the backend never sees them: a
replay of its 200s shows the load the limit let through, not the load that
arrived. With `"include_rejected": true` (timed layout only; on for a new
profile, while a profile created before the option keeps it off until it is
turned on) the builder also reads the model's 429s in the slice and puts them
back:

- **Retries count once.** The 429s of one session with the same messages
  (system messages ignored: some clients stamp the time into them) within
  30 minutes of the first are one rejected request. Without a session id, the
  same messages alone.
- **A retry this backend served in the window moves.** That request is already
  in the dataset; it arrived at its first 429, so it goes out then
  (`timing.origin: "retried"`, `timing.rejected.waited_s`).
- **A retry another backend served** is that backend's request: left out. The
  builder sees this only for requests with a session id, by reading the
  sessions' later requests (up to 30 minutes after the window).
- **Everything else is added** at the time it arrived
  (`timing.origin: "rejected"`), for this backend's share of the model's
  served requests in the window: a 429 names no backend, and a stable hash of
  the request picks which ones, so a rebuild picks the same.

An added request was never answered, so the length the replay fixes its
output to (`fixed_output_lengths`) is taken, in order, from: its retry served
after the window; the reply a later request of its session carries
(characters × tokens per character, calibrated on the session's served turns,
0.65 without enough of them); or a draw from the window's served requests.
`timing.rejected.output_source` says which. A draw is not exact for one
request but right on average: on served requests of the busiest 429 hours of
three production models, the estimated total output tokens per hour came out
within 0–2 % overall and 5–10 % per hour. It is not capped at the request's
`max_tokens` (capping pulled the total down by about 8 %).

Added and moved requests carry `rt_s: null` (an added one's assumed latency
is `rt_s_est`, a moved one's logged latency `rt_s_logged`): production never
ran the one and ran the other later, so equivalent throughput does not read
them as production's load. They still run in the replay, and a later turn of
the session waits for them.

`current.timed.rejected` summarizes it: the 429s read (`rows_429`), the
requests they collapse into (`turns`), the `outcomes` (`retry_in_window`,
`served_by_another_backend`, `another_backends_share`, `added`), `added`,
`moved`, `added_share` (added against the served requests: the load the limit
kept away from this backend), `backend_share`, and where the output lengths
came from. A timed replay of such a dataset reports `rejected_requests`,
`rejected_error_rate`, `rejected_e2e_p50_ms` and `admitted_e2e_p50_ms` (the
served ones, with the added ones running alongside) on top of the usual
metrics, which cover every request.

## 6. Point a benchmark at the profile

Set the replay module's params in the benchmark (admin API or the editor):

```json
{ "module_name": "replay",
  "params_json": {
    "dataset_source": "auto",
    "dataset_profile": "glm5-ondemand",
    "dataset_max_age_hours": 0,
    "concurrency": 5,
    "max_samples": 1000
  } }
```

- `dataset_path` is ignored under `auto` — leave it out.
- `dataset_max_age_hours: 0` disables the staleness warning, which is usually
  what you want for a manual-only profile: it is *meant* to sit until you
  rebuild it. Leave it at 48 if you would rather be told the data is old.
- Saving is rejected with a 400 if `dataset_profile` names a profile that does
  not exist.
- The profile needs a published build with a build ID and content digest.
  Otherwise submission returns HTTP 409 with “has no verifiable build”
  before queueing any work.
- `steady_state_only: true` (off by default) measures throughput over the
  part of the run where every concurrency slot is busy: from the start of the
  `concurrency`-th request to the start of the last. At the end of a run fewer
  requests are left than slots, and with long-tailed request times one long
  request can hold the run open for a large share of its wall time; which one
  lands there changes from run to run. With the switch on, `input_tpm`,
  `output_tpm`, `cached_tpm` and `uncached_input_tpm` (and the card-normalized
  figures derived from them) cover the steady part only; the full run's are
  kept as `*_tpm_full_run`, and the run reports `steady_state_window_s` and
  `steady_state_fraction`. Two slot figures answer different questions:
  `steady_state_slot_utilization` is the share of slot time requests held
  inside the steady window; it should be close to 1, and clearly below 1 means
  slots stood empty while requests waited (the load generator did not keep
  up). `slot_utilization_full_run` covers the whole run, ramp-down included, so
  it reads below 1 on a healthy run and says nothing about the load generator.
  Latencies still cover every request. Closed-loop (fixed concurrency) replays
  only.

### Timed replay (`schedule: timed`)

A timed dataset is replayed with `"schedule": "timed"` instead of
`concurrency`:

```json
{ "module_name": "replay",
  "params_json": {
    "dataset_source": "auto",
    "dataset_profile": "glm5-timed",
    "schedule": "timed",
    "warmup_s": 30
  } }
```

- **When each request goes out.** A request that follows no earlier turn is
  sent at its `at_s`. A later turn of a session is sent `think_s` after the
  turn it follows finishes **on the engine under test**: a faster engine
  brings the next turn sooner, as it would in production, and a slower one
  delays it. There is no client concurrency limit; the engine sees the
  load the schedule makes.
- **Latency** is measured from each request's due time, not from when the
  client sent it, so a client that falls behind cannot hide it.
  `schedule_lag_p99_s` is how late requests went out; above `max_lag_s`
  (default 2 s) the run is marked `fell_behind` and fails its redline.
- **Before the run** the engine's prefix cache is flushed (SGLang
  `/flush_cache`, vLLM `/reset_prefix_cache`; `cache_flushed` says whether one
  answered), and requests due in the first `warmup_s` seconds are sent but not
  measured, so every config starts from the same state.
- **Safety cap.** At most `max_in_flight` (default 512) requests are open at
  once; past it, requests wait (the wait counts as latency) and
  `max_in_flight_hit` is set.

Metrics, over the measured requests: `e2e_p50_ms` / `e2e_p90_ms` /
`e2e_mean_ms` (due time to last token), `ttft_*` (from the due time too),
`tpot_p50_ms`, `session_time_p50_s` / `_mean_s` (first turn due to last turn
done, for sessions of two or more measured turns), and the run's context:
`measured_requests`, `warmup_requests`, `schedule_s` against `replay_s`,
`in_flight_mean` / `in_flight_max`. The throughput keys (`input_tpm`,
`output_tpm`, …) are left empty: the schedule sets the throughput, so it is
not a result. A dataset without `timing` is refused at the start.

#### Equivalent throughput

The run's own TPM is set by the schedule, but its latencies are not: a
faster engine finishes the same requests sooner, holding fewer in flight.
`equivalent_tpm` turns that into the traffic the engine would serve behind a
least-connections load balancer, which keeps its backends at about the same
number of requests in flight, n. By Little's law a backend at n completes
n / W(n) requests per second, W(n) being its mean latency at n, so over the
time production spends at each n:

    equivalent_tpm = Σ p(n) · n̄(n) · T / W(n)   over n ≥ 2, × 60

- **p(n), n̄(n): production's time at each concurrency,** from the dataset's
  logged send times and latencies (`timing.at_s`, `timing.rt_s`). They are the
  same for every run of the dataset. At n ≤ 1 a balancer has no choice, so
  those levels are left out.
- **T: production's tokens per request** (prompt + completion, from each
  capture's usage block), also fixed, so output-length noise between runs
  stays out of the score.
- **W(n): this run's mean latency at n,** each request placed at the mean
  number in flight over its own lifetime, latency from send to last token.
  Which requests run at n depends on the engine, so their sizes are matched
  to production's mix at n: each request's size comes from its logged token
  counts (a + b·uncached + c·cached + d·output, the load reading's model,
  fitted once on the logged latencies), and W(n) = s_ref(n) · Σ latency /
  Σ size. Levels with fewer than 20 requests are not measured.
- **Levels the run did not reach.** A faster engine holds fewer requests in
  flight on the same schedule and may never reach production's busiest
  levels; a slower one may skip its quietest. Such a level gets the lower
  bound its neighbours give (throughput does not fall, and latency does not
  drop, as concurrency rises), so an engine is never credited with more than
  it showed.

Read it together with:

| Metric | Meaning |
| --- | --- |
| `equivalent_coverage` | share of production's busy time (n ≥ 2) the run measured; the rest is bounded as above |
| `equivalent_busy_share` | share of production's time at n ≥ 2. Near 0 the traffic is too light for throughput to matter, and the score carries little |
| `equivalent_size_matched` / `equivalent_size_r2` | whether sizes were matched (0 when the captures carry no usage counts: plain means then), and how much of the logged latency the size model explains |
| `equivalent_little_error` | the run's completions predicted from its own time and mean latency at each level, against the actual count, less one. Not zero even on production's own logged timeline: time is counted at the level of each moment, a request at its average level over its life, and the two differ most at n = 1. A few percent is normal on real traffic; much more means the curve does not account for the run |
| `equivalent_tpm_logged` | the same score from the logged latencies. Production ran on its own hardware and was timed at the gateway, so this is a reference, not a baseline |

The run's result also keeps what is behind the score, so it can be recomputed
later from the dataset and the stored result alone:

- `equivalent_curve`: per level, the time share, in-flight count, latency,
  request count and TPM.
- `equivalent_requests`: each request's send and end time (seconds from the
  schedule's start, null when it was never sent), whether it succeeded, and its
  prompt + completion tokens, as columns in dataset order. About 25 KB per
  1,000 requests; runs over 20,000 requests keep only the score and the curve.

Compare `equivalent_tpm` only between runs of the same dataset.

## 7. Submit and trace the result

Use `POST /submissions/benchmarks/{slug}/submit`. The API selects the rolling
build before enqueueing the job. After the worker opens it, check
`GET /submissions/{id}`. A native run can show both provenance and display
metrics, as in this excerpt.

```json
"runs": [{
  "module_name": "replay",
  "params_json": {
    "dataset_path": "/app/dataset/replay/auto/glm5-ondemand/pins/s241-r720__20260805T094230Z__1785838024.jsonl.gz",
    "dataset_resolved": {
      "profile": "glm5-ondemand",
      "build_id": "20260805T094230Z",
      "sha256": "62c2021e...5f9610a",
      "path": "/app/.../builds/20260805T094230Z.jsonl.gz",
      "pinned_path": "/app/.../pins/s241-r720__...jsonl.gz",
      "records": 2000,
      "built_at": "...", "window_start": "...", "window_end": "...",
      "age_hours": 0.1, "stale": false
    }
  },
  "metrics_json": { "dataset_id": "20260805T094230Z",
                    "dataset_sha256": "62c2021e7a6f9f94", "...": "..." }
}]
```

`dataset_id` / `dataset_sha256` are also display metrics, so they show on the
submission page next to the numbers.

Two nearby submissions can select different rolling builds. Compare the full
digest from `dataset_resolved` when checking dataset identity. The display
metric can be abbreviated. `pinned_path` is a temporary hard link that protects
the running replay. Retention can remove the original `builds/` file later.

**Sizing rolling storage.** After publication the collector checks the
execution snapshots and recorded module inputs of queued and running jobs.
These builds remain available even when their minimum age expires. This
allows a later module or a restarted worker to open the same input. Terminal
jobs release this protection. Freeze a build to keep it beyond execution.

Each publication also protects the previous pointer for one cycle while
submissions that read it commit. Even with `keep_builds=1` and
`min_retain_hours=0`, allow space for the current and previous builds,
plus staging files and any other active references. Older unreferenced
files become eligible on the next successful cleanup. If the collector
cannot determine the protected files, it skips deletion for that cycle.

## 8. Freeze a build into a static dataset (make a comparison reproducible)

To reuse one build across comparisons, freeze it and use the returned
`path`. Avoid copying a temporary pin or rolling build path into a fixed
benchmark. Neither path is permanent.

```bash
# Freeze build row {build_row_id} of profile {id} under a slug you choose.
curl -sS -X POST "$API/replay-datasets/profiles/$PROFILE_ID/builds/$BUILD_ROW_ID/freeze" \
  -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"acceptance-2026-q3"}'
# → {"name":"acceptance-2026-q3",
#    "path":"/app/dataset/replay/frozen/acceptance-2026-q3.jsonl.gz",
#    "records":2000,"sha256":"…","source_profile":"glm5-ondemand", …}
```

What freezing does, and why it is safe:

- It **hard-links** (no copy, no data movement — instant even for a multi-GB
  build) the build's bytes into `<datasets>/replay/frozen/<name>.jsonl[.gz]`,
  a directory **outside** the rolling `builds/` tree. Retention (`prune`) never
  looks there, the profile can be deleted, the whole `auto/` tree can be swept —
  the frozen file survives all of it. When the filesystem refuses to link, it
  falls back to a byte-faithful copy.
- Repeating the same freeze as the same owner returns the existing sample.
  Reusing a name with a different owner, source build or digest returns 409.
- The returned `path` is what you paste into a **`dataset_source=fixed`**
  benchmark's `dataset_path`. Gzip works identically on `fixed` and `auto` —
  both go through the same extension-dispatched loader — so a `.jsonl.gz` frozen
  file needs no conversion.
- A provenance sidecar (`<name>.meta.json`) records the source profile, build id,
  sha256 and traffic window next to the file, so a frozen dataset is always
  traceable even without the database.

List and delete them:

```bash
curl -sS "$API/replay-datasets/frozen" -H "$AUTH"
# → {"frozen":[{"name":"acceptance-2026-q3","path":"…","records":2000,
#              "used_by":["Q3 GLM-5 acceptance"], …}], "collector_configured":true}
```

After checking ownership and references, use
`DELETE /replay-datasets/frozen/{name}` to remove an unused sample.
Queued or running submissions and unarchived benchmark references block
deletion with 409. The old `force` query parameter cannot override this.

An automation client retiring its own sealed definitions can use
`POST /replay-datasets/frozen/{name}/release`. Supply `source_profile`,
`source_build_id`, the full `sha256` and a `benchmarks` array of matching
`{id, digest}` references, using each definition's `sealed_digest`.
The service archives the named, matching definitions before removal.
Archive and removal can complete separately. If a collector failure
interrupts removal, check the state and retry the same release. This route
applies to frozen samples from builds. Uploaded datasets use the delete route.

Freezing needs the collector (it is the writer of the datasets volume);
**listing does not** — it reads the volume directly, so the frozen inventory is
visible even when the collector is down. Deleting goes through the collector
when one is configured; an installation without one (frozen datasets only, by
import) has the backend delete the files itself.

---

## 9. Download a build's dataset file

An administrator can download the file for a ready build while it remains
on the datasets volume. The SHA-256 on the build row covers its uncompressed
contents.

```bash
curl -sS -L -OJ \
  "$API/replay-datasets/profiles/$PROFILE_ID/builds/$BUILD_ROW_ID/download" \
  -H "$AUTH"
# → glm5-ondemand-20260823T093502Z.jsonl.gz   (Content-Disposition names it)
```

- Served by the **backend off the datasets volume**, not proxied through the
  collector — so a download still works while the collector is down, exactly
  like `GET /replay-datasets/frozen`.
- Auth may be passed as `?token=…` instead of the header, because a browser
  download is a plain navigation that cannot set one (same escape hatch the SSE
  log stream uses). The admin UI's **Download** link, next to Freeze in the
  build history, uses that form so the browser streams a multi-hundred-MB file
  straight to disk.
- A build row outlives its file: retention prunes `builds/` while the history
  stays. A pruned build answers **404**. In **History**, the UI shows **pruned**
  and hides Download and Freeze for that row (`downloadable: false`). Freeze a
  build before cleanup if you need to keep its file.
- A build that is not `ready` answers **409**.

---

## 10. Move a dataset to another installation: download, then import

A replay dataset can be benchmarked anywhere once it is there: download a build
(section 9) or a frozen dataset from one installation, and import the file into
another as a frozen dataset. Benchmarks there then replay exactly the same
requests. An import is always frozen. The admin page reads the source profile
and build ID from a downloaded build's filename. When you replace the file,
check the new source fields before importing. A custom destination name stays
in place.

```bash
# On the source installation: a frozen dataset's file.
curl -sS -L -OJ "$API/replay-datasets/frozen/acceptance-2026-q3/download" -H "$AUTH"

# On the destination: the file is the request body (.jsonl or .jsonl.gz, told
# apart by its first bytes); the name becomes the frozen dataset's name.
curl -sS -X PUT -T glm5-ondemand-20260823T093502Z.jsonl.gz \
  "$DEST_API/replay-datasets/frozen/glm5-q3?source_profile=glm5-ondemand&source_build_id=20260823T093502Z" \
  -H "$DEST_AUTH" -H "Content-Type: application/octet-stream"
# → {"name":"glm5-q3","path":"/app/dataset/replay/frozen/glm5-q3.jsonl.gz",
#    "records":2000,"sha256":"…","origin":"upload", …}
```

- The upload streams into the datasets volume and appears only once every
  record has been checked to be one the replay runner can read. A file that is
  not a replay dataset answers **422** with the first line that is not; a taken
  name answers **409**; one larger than `REPLAY_IMPORT_MAX_GB` (20 by default)
  answers **413**.
- While an import runs, `GET /replay-datasets/frozen` lists it under
  `importing` (`state` `uploading` with the bytes received, then `checking`
  with the records checked), and another import of the same name answers
  **409**. The check runs to the end even if the client goes away: the dataset
  appears when it is done. An upload stopped before it finished leaves nothing
  behind, and an import whose backend died frees its name within two minutes.
- `sha256` is of the uncompressed content, as a build's is, so an imported build
  keeps the hash it had where it was built. `source_profile` and
  `source_build_id` are optional provenance, shown with the dataset.
- The backend writes the file itself, so an import works without the collector.
- In the admin UI, **Import…** above the frozen datasets does the same, filling
  the name and provenance in from a downloaded build's file name; each frozen
  dataset has a **Download** link.
- Point a `fixed`-source benchmark at the imported dataset's `path`, as for any
  frozen dataset.

---

## The whole thing, as a script

```bash
#!/usr/bin/env bash
set -euo pipefail
API=${API:?}; ID=${PROFILE_ID:?}
AUTH="Authorization: Bearer ${LLMBENCH_API_KEY:?}"

BUILD=$(curl -sf -X POST "$API/replay-datasets/profiles/$ID/build" -H "$AUTH" \
        | python3 -c 'import json,sys; print(json.load(sys.stdin)["build_row_id"])')
echo "build $BUILD queued"

while :; do
  read -r STATUS ERR < <(curl -sf "$API/replay-datasets/builds/$BUILD" -H "$AUTH" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], (d.get("error") or "-").replace(" ","_"))')
  [[ "$STATUS" == "ready"  ]] && break
  [[ "$STATUS" == "failed" ]] && { echo "build failed: $ERR" >&2; exit 1; }
  sleep 20
done

curl -sf "$API/replay-datasets/profiles/$ID" -H "$AUTH" \
  | python3 -c 'import json,sys; c=json.load(sys.stdin)["current"]; print(c["build_id"], c["sha256"], c["records"])'
```

---

## Endpoint reference

| Method | Path | Purpose |
|---|---|---|
| GET | `/replay-datasets/profiles` | list profiles, each with its `current` build |
| POST | `/replay-datasets/profiles` | create |
| GET | `/replay-datasets/profiles/{id}` | one profile + `current` (hash, records, summary) |
| PUT | `/replay-datasets/profiles/{id}` | update (partial; `name` is immutable) (owner) |
| DELETE | `/replay-datasets/profiles/{id}` | delete policy + history; dataset FILES are left on disk (owner) |
| POST | `/replay-datasets/profiles/{id}/build` | trigger a build → `build_row_id` |
| POST | `/replay-datasets/profiles/{id}/probe` | count what the filters match in the last N hours (owner) |
| POST | `/replay-datasets/probe` | the same count for an unsaved source and filters |
| POST | `/replay-datasets/values` | the most common `model` or `forwarded_to` values the store has seen |
| GET | `/replay-datasets/profiles/{id}/builds` | build history (`?limit=`, newest first) |
| GET | `/replay-datasets/builds/{id}` | one build by the id the trigger returned |
| GET | `/replay-datasets/profiles/{id}/builds/{build_row_id}/download` | download the build's dataset file as published (`?token=` accepted; 404 once pruned) |
| GET | `/replay-datasets/health` | per-profile freshness vs `max_age_hours` |
| GET | `/replay-datasets/names` | enabled profile names (feeds the editor's suggestions) |
| POST | `/replay-datasets/profiles/{id}/builds/{build_row_id}/freeze` | freeze a ready build into a permanent `frozen/<name>` dataset → its path |
| GET | `/replay-datasets/frozen` | list frozen datasets, each with the benchmarks (`used_by`) that replay it |
| DELETE | `/replay-datasets/frozen/{name}` | delete a frozen dataset (`?force=true` to override the in-use guard) |
| GET | `/replay-datasets/frozen/{name}/download` | download a frozen dataset's file (`?token=` accepted) |
| PUT | `/replay-datasets/frozen/{name}` | import the request body (a `.jsonl` or `.jsonl.gz` file) as a frozen dataset (`?source_profile=&source_build_id=` optional; `?token=` accepted) |

Profiles, builds, probes and values, and the list of frozen datasets, are open
to admins and service accounts; *owner* means an admin, or the service account
that created the profile. Downloading, freezing, importing and deleting are
admin-only.
