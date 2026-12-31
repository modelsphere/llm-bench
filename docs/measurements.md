# Create, run and inspect a benchmark

[中文](measurements.zh-CN.md) · [API contract](api/for-autotune.md) · [Upgrade notes](upgrading.md)

Use **Measurement only** when an external evaluator such as AutoTune owns the
quality thresholds and point selection. LLMBench records observations. A
completed submission in this mode has no native score, verdict or leaderboard
entry. Leave the option off for LLMBench's own weighted scores and redlines.

## Publish a version

1. Sign in as an administrator. Under **Admin → Manage Benchmarks**, create a
   benchmark or use **Clone**. A clone starts as a separate draft with the
   source mode and group tags. Pick a new slug, name and version. Keep a shared
   group such as `Serving/BFCL` to find related versions together.
2. For a new benchmark, choose the mode before saving. For a small measurement
   example, add just **BFCL V4 subset** and select `bfcl-v4-smoke-v1`.
   Check the module settings, dataset availability and endpoint compatibility.
   Measurement-only modules require a measurement producer. Leave weights,
   redlines and cascading skips out of this mode.
3. Save the draft. Measurement-only creation opens the saved editor. When
   returning from the list, use **Edit**. Choose **Preview available metrics**
   and expand the instance. Review metric IDs, units, dimensions and statistics.
   A preview performs no inference. After edits, save and preview again.
4. Choose **Seal saved version** and read the slug and configuration hash in
   the confirmation. Sealing is permanent. You can still change the name,
   description, groups and status. Changing the modules or version requires a
   new benchmark. A regular reversible lock cannot substitute for a seal.
5. Set **Status** to **Active** and save. Check the public benchmark page for
   the version, configuration hash and sealed catalog. A measurement-only
   benchmark accepts submissions only while active and sealed.

Users without admin privileges can submit an endpoint. They cannot create,
clone, preview drafts or seal definitions through the management UI. A service
account can manage only the definitions it owns through the API. Treat YAML
exports as sensitive because they may carry module credentials.

## Submit an endpoint

Open a saved submission link and sign in or create an account to return to
that page. If your profile cannot load, choose **Retry** in the account
notice. You do not need to register again.

Use **Submit your model** and supply a URL reachable from the worker, the
served model name and any credential. **Test connection** checks the current
inputs. Changing the model, URL or key invalidates the check. On the review
screen, verify the benchmark ID, version, hash and any concurrency changes.

- For a standalone BFCL benchmark, choose **BFCL concurrency grid** and enter
  `1, 3, 8`. This requests three separate levels for this submission. Use
  2–16 strictly increasing integers in 1–128, subject to the server's concurrency
  and execution time limits. Other override modes are mutually exclusive.
- **Module defaults** keeps the benchmark configuration. A fixed concurrency
  produces one point. If the definition already specifies a grid, you cannot
  override it with a single concurrency value.
- A single-module page such as `/modules/bfcl_v4/submit` runs the module
  defaults and permits a concurrency override when supported. Ad-hoc results
  are private to the owner and administrators. Administrators can follow
  **Create a benchmark to customize parameters** to start with that module.

A version conflict blocks submission. Choose **Reload benchmark**, review the
new definition, then reselect concurrency settings. The form retains endpoint
inputs during this reload. A connection failure after submission can leave the
outcome uncertain. Check **My Submissions** before submitting again. The
benchmark link opens the current definition. **Submitted config** identifies
the configuration used for that submission when its hash was recorded.

### Video generation

Choose one measurement-only module per input format. Use `perf_video_t2v` for
JSONL prompts, `perf_video_flf2v` for first and last frames or `perf_video_r2v`
for ordered reference images. Put each [image ZIP](../bench/examples/README.md#video-image-datasets)
on shared storage and set **Dataset Path** to the worker-visible path.
Sealing records the path only. Give each dataset version its own filename.

**Request Template** maps each sample to the JSON body of a POST to **Submit Path**.
Use whole-value placeholders for the submitted model and the sample inputs.
Set fixed generation options using the provider's field names and JSON types.
Keep secrets out of this public configuration. Supply the API key at submission.

```json
{
  "engine": "{{model}}",
  "input": {"text": "{{prompt}}", "frames": ["{{first_frame}}", "{{last_frame}}"]},
  "options": {"duration": 8, "fps": 25, "resolution": "720p"}
}
```

- **Image Encoding** selects raw Base64 or a data URI. Configure the reference
  count limit separately from the background.
- Use `{{reference_images}}` for an array of images. Inside a list, use
  `{"$each":"reference_images","item":{"url":"{{image}}"}}` for one object per image.
- Missing optional values are omitted. To omit a whole block, use
  `{"$if":"background_image","then":{"url":"{{background_image}}"}}`.
  An optional `else` supplies a fallback.
- Set **Task Id Field** to the ID in the submit response. The default poll
  uses GET with a **Status Path** like `/tasks/{id}`. For a read-only POST
  poll, configure the query path and set **Status Template** to a body such
  as `{"job":"{{id}}"}`. Only status queries are retried.
- Set the status field, success and failure values, and video URL field.
  Response paths support array indices such as `files.0.src`.

Submit the service base URL and model name after sealing and activating the
benchmark. **Test connection** calls `/health` by default. Samples run serially.
The worker measures all three metrics locally. The generation API supplies
task IDs, status and output links. Request options and response metadata
never supply dimensions, frame counts or timing.

| Metric | Population and time interval |
|---|---|
| Mean latency (`e2e_latency`, `mean`) | Average over successful requests, from submission after encoding to the first valid video URL. Stored in ms and displayed in seconds. |
| Success rate (`success_rate`) | Successful generations divided by attempted generations. Polls and poll retries do not count as new attempts. |
| Output pixel throughput (`video.output_pixel_rate`) | Sum of width × height × actual frames across successful MP4s, divided by 1,000,000 and by elapsed seconds from the first submission to the last outcome. The window includes failures and timeouts. |

The worker continues after a failed generation, timeout or invalid video URL.
If all attempts fail, the point fails with `all_requests_failed` and reports
only a zero success rate. Authentication errors, invalid configuration,
dataset errors and cancellation stop the batch without aggregate readings.

Set `VIDEO_DOWNLOAD_BASE_URL` on both the worker and API to the trusted
output directory, e.g. `http://router:8080/download/output/`. Use the Compose
environment or Helm `app.extraEnv`. After generation, the worker downloads
only direct MP4 filenames in that directory, without query strings, redirects
or generation credentials. Each download is limited to 512 MiB and 60 seconds.
The worker runs `ffprobe` on each local file (120 seconds maximum), counting
decoded frames if the container lacks a reliable count. Both steps are
outside the measurement window. Any missing or unreadable successful file
leaves throughput null with `insufficient_coverage`. Latency and success rate
are unaffected. Compare runs using the same inputs and output settings.

The Phanmovie V3 [text](../benchmarks/phanmovie-v3.yaml),
[frame pair](../benchmarks/phanmovie-frames-v1.yaml) and
[MSR](../benchmarks/phanmovie-msr-v1.yaml) examples each run six samples.
For those examples, use the server root without `/v1` and model `phan-m1`.
Let queued jobs finish before updating the worker image. Import the new
definitions under unused slugs and seal them. Historical submissions retain
their original measurements and links.

## Interpret a result

| Where to look | How to read it |
|---|---|
| Submission header | Queue and execution status, model, source link and any error. Expand **Execution details** for the hashes and worker attempt. |
| Module run | A separate run ID identifies each occurrence of a module. Expand **Stored run parameters** as the owner or admin. For fixed overrides, check the effective value in the notice and the point axes. |
| Measurement points | Points stay in execution order. Expand one for exact values, statistic, dimensions and units. A leading ≈ marks a rounded summary. A missing reading has a reason. A metric outside the declared capabilities has no row. |
| GuideLLM Auto | A probe can be repeated at the same concurrency. Even a converged search can finish at the lowest concurrency with readings outside the search SLO. Check the final confirmation against the stored thresholds. Without a final confirmation, the native report can fall back to a probe. Check the stop reason. A search SLO change calls for a new measurement. |
| BFCL | Compare `case_concurrency` with the requested grid. A timed-out point, a canceled point and a level with no recorded point are distinct. A missing observation is not a zero. Use `ttft` for first generated token and `bfcl.answer_ttft` for first answer token. |
| Historical evidence | Mapped values show original keys. Unknown confirmation, unrecorded concurrency and unmapped fields stay explicit. The original metrics and verdict remain available. |

To compare repeated GuideLLM Auto confirmations, expand each point. Check
the recorded random seed, request and duration limits, warmup and cooldown
fractions, and measured request count when available. A truncated sample
can have noisier percentiles. A final confirmation identifies which point
to inspect. It does not guarantee a full sample. For example, at concurrency
4 with a target of 5 requests per slot, GuideLLM aims for 20 requests.
Check the measured count separately because of time limits and the
warmup and cooldown windows.

BFCL `case_concurrency` limits simultaneous cases. One case can issue
several HTTP requests. In measurement-only mode a point may finish grading
and show accuracy even if a required metric is unavailable or telemetry
coverage is too low. Look for a collection warning beside the point and
check `point_diagnostics[point_id].collection_issues` on that run. AutoTune
skips points with these issues. A missing optional reading alone does
not imply that the point was excluded.

For a native BFCL grid, **Completed** describes execution. A completed level
can lack required scoring inputs, miss a coverage requirement or fail the
native rules. The report prefers qualifying levels, then higher `total_tpm`
(tokens per minute), then lower concurrency. If none
qualify, any reported point is diagnostic only. The page shows recorded
native values directly without converting per-second readings. Measurement-only
submissions leave eligibility and selection to the external evaluator.

When a worker saves a shared BFCL archive, the owner or an administrator can
choose **Download BFCL archive** on that run. Match its submission and run IDs
to the result. Keep archives private because they can include model responses.
If the file has been removed, the recorded points remain available.

While queued or running, the detail page refreshes automatically. Owners and
admins can cancel and download the log so far after its first flush. If a run
is canceled before it starts, there may be no log. Worker redelivery can
increase the attempt number. Progress resets when the submission returns to
the queue. The page shows the current attempt. Logs may include earlier
attempts, separated by markers. Size limits can truncate older lines.
Submission times use the browser’s time zone. Timestamps without a stated
offset are interpreted as UTC. The original offset of an incorrectly stored
historical timestamp cannot be inferred.

After a failure or cancellation, **New submission**
opens a fresh form for the current definition. Re-enter the URL and credentials.
The original submission remains available. **Retry** on a load error only
reloads the page data.

## Verify a deployment

Use a disposable draft and a test endpoint. Confirm that editing a sealed
name preserves the configuration hash, cloning keeps the source unchanged and
changing the source after a preview prevents sealing with the old hash.
Check an ordinary account can submit the active version but cannot enter the
admin editor. For a queued test, cancel it and reopen the detail page. For a
finished test, check that every recorded BFCL level and missing reason agrees
with `GET /submissions/{id}`. These checks exercise the web and API paths.
Validate real model performance and workload isolation separately.
