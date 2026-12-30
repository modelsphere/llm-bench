# Example datasets

Small inputs for checking the benchmark pipeline. The image modules use
separate ZIPs on shared storage, which you can generate locally.

| File | Used by | What it is |
|---|---|---|
| `hallucination.json` | `hallucination` | A question answerable only from the document it comes with |
| `tool_call.json` | `tool_call_success` | A request with one tool that the answer needs |
| `replay-smoke.jsonl` | `replay` (fixed source) | 20 short requests in the replay format |
| `video.jsonl` | `perf_video` | One text-to-video prompt per line, e.g. `{"prompt":"A boat on a lake."}` |

`model` in each request is replaced with the model under test at run time.

For real measurements, point the modules at your own data: a captured request
for the two probes (`dataset_path`), and a replay file or a rolling collection
profile for `replay` — see `docs/replay-datasets.md`. The academic suites
behind `opencompass` are public and fetched with
`scripts/fetch_academic_datasets.py`.

## Phanmovie image datasets

Run `uv run --project platform/backend python bench/examples/video_zips.py ./video`
from the repository root. Copy the resulting ZIPs into the shared directory
mounted at `/app/dataset/video/` on the worker. Each ZIP contains a UTF-8
`dataset.jsonl` at its root. Each nonblank line is one sample.

**First and last frames** (`perf_phanmovie_frames`, `first-last-v1.zip`) require
both frames. Omit the prompt to let Phanmovie use its default.

```json
{"prompt":"A ball rolls to the right.","first_frame":"images/first.png","last_frame":"images/last.png"}
```

**MSR** (`perf_phanmovie_msr`, `msr-v1.zip`) requires a nonempty prompt
and at least one image. Use up to four ordered subjects (Image1, Image2,
etc.) and optionally one background. A background alone also works.
Omitting the background disables automatic subject reclassification.

```json
{"prompt":"The ball in Image1 bounces.","reference_images":["images/subject.png"],"background_image":"images/background.png"}
```

Each image is a ZIP-relative file path or an object of the form
`{"base64":"<raw Base64 of the file>"}`. Use PNG, JPEG or WebP. Remote URLs,
absolute paths and paths containing `..` are rejected. Each decoded image
may be up to 24 MiB. Each JSONL record and the final Base64-encoded JSON
request must each fit in 32 MiB.

Create a measurement-only Benchmark with one module, set `dataset_path` to
the ZIP path, seal and enable it, then submit the Phanmovie base URL and
model `phan-m1`. The connection check calls `/health`. Samples run serially.
Timing starts after ZIP reading and image encoding and ends at the first
valid video URL. Downloads are separate. Results list successful videos
in sample order. If a row fails, earlier successful links remain available.

Sealing records the path only. Use a new filename and Benchmark version
when replacing data so existing runs stay reproducible.
