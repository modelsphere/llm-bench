# Example datasets

Small inputs for checking the benchmark pipeline. The image modules use
separate ZIPs on shared storage, which you can generate locally.

| File | Used by | What it is |
|---|---|---|
| `hallucination.json` | `hallucination` | A question answerable only from the document it comes with |
| `tool_call.json` | `tool_call_success` | A request with one tool that the answer needs |
| `replay-smoke.jsonl` | `replay` (fixed source) | 20 short requests in the replay format |
| `video.jsonl` | `perf_video_t2v` | One prompt for the v1 smoke test |
| `video-v2.jsonl` | `perf_video_t2v` | Six English and Chinese prompts covering camera, object and crowd motion |

`model` in each request is replaced with the model under test at run time.

For real measurements, point the modules at your own data: a captured request
for the two probes (`dataset_path`), and a replay file or a rolling collection
profile for `replay` — see `docs/replay-datasets.md`. The academic suites
behind `opencompass` are public and fetched with
`scripts/fetch_academic_datasets.py`.

## Video image datasets

For the six-sample v2 benchmarks, point the generator at a local Phanmovie
dataset containing `phanmovie.json` and `assets/`. Run from the repository root.

```sh
uv run --project platform/backend python bench/examples/video_zips.py ./dataset/video \
  --phanmovie-dataset /path/to/phanmovie-dataset
```

This keeps the illustrated ball examples and adds entrances, exits and
photographic transitions for frame pairs. Reference jobs include a wooden
boat, laptop, robot arm, cat and an ordered cat/desk pair. The generator
uses the original first, last and reference JPEGs and four stills from
`assets/wan2_2_i2v/` (02, 03, 07 and 09). Keep the original source and
license information with your local dataset. No audio is used.

Compose mounts `./dataset/video/` at `/app/dataset/video/`. For a cluster,
copy the ZIPs to the corresponding worker volume. For the self-contained
single-sample v1 examples omit `--phanmovie-dataset` and use the v1 paths.
The generator refuses to overwrite existing files. Each ZIP contains a UTF-8
`dataset.jsonl` at its root. Each nonblank line is one sample.

**First and last frames** (`perf_video_flf2v`, `first-last-v2.zip`) require
both frames. The prompt is optional.

```json
{"prompt":"A ball rolls to the right.","first_frame":"images/first.png","last_frame":"images/last.png"}
```

**Reference images** (`perf_video_r2v`, `msr-v2.zip`) require a prompt
and at least one subject or background image. Subject order is preserved.
Configure `max_reference_images` for your API. Its default is 16 and the
Phanmovie example sets it to 4. A background is counted separately.

```json
{"prompt":"The ball in Image1 bounces.","reference_images":["images/subject.png"],"background_image":"images/background.png"}
```

Each image is a ZIP-relative file path or an object of the form
`{"base64":"<raw Base64 of the file>"}`. Use PNG, JPEG or WebP. Remote URLs,
absolute paths and paths containing `..` are rejected. Each decoded image
may be up to 24 MiB. Each JSONL record and the final Base64-encoded JSON
request must each fit in 32 MiB.

Create a measurement-only Benchmark with one module, set `dataset_path` to
the ZIP path, then configure the [API template](../../docs/measurements.md#video-generation).
Seal and enable it, then submit the base URL and model name.
The connection check defaults to `/health`. Samples run serially.
Per-request timing starts after ZIP reading and image encoding and ends at
the first valid video URL. The worker continues after individual generation
failures. Results list successful videos in sample order. For pixel throughput,
configure the trusted MP4 directory as described in the [measurement guide](../../docs/measurements.md#video-generation).

Sealing records the path only. Use a new filename and Benchmark version
when replacing data so existing runs stay reproducible.
