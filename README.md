# LLMBench

> **0.5.0-rc.1** supports standalone benchmarks and [LLM AutoTune](https://github.com/modelsphere/llm-autotune) 0.5.0-rc.1.
> Before upgrading an older installation, [drain queued and running work and back up the database](docs/upgrading.md#introducing-execution-snapshots-and-measurements).
> The history migration keeps original scores and does not rerun benchmarks.

Point LLMBench at an OpenAI-compatible endpoint to run an ordered suite
of modules. Choose **Measurement only** to collect observations for an
external evaluator such as AutoTune. For a native leaderboard, use
LLMBench's scores and redlines. Each benchmark submission captures the
definition and execution inputs before it enters the queue.

[Create, submit and inspect a benchmark](docs/measurements.md) ·
[中文使用指南](docs/measurements.zh-CN.md) ·
[Command-line client](platform/README.md#command-line-client)

## What it measures

| Module | What it does |
|---|---|
| `perf_guidellm_sweep` | Throughput and latency (TTFT, TPOT, ITL at p50/p90/p99) across concurrency levels, via [guidellm](https://github.com/vllm-project/guidellm). Grid mode, or **auto** mode: it searches for the highest concurrency that still meets your SLO — doubling, then binary search, then a confirmation run — with each probe isolated in its own process. |
| `perf_guidellm` | The same measurement at one concurrency level. |
| [`perf_video_t2v`](benchmarks/video-smoke-v1.yaml) | Text to video from one prompt per JSONL row. |
| `perf_video_flf2v` | First and last frames to video from [paired images](bench/examples/README.md#video-image-datasets) and an optional prompt. |
| `perf_video_r2v` | Reference images to video from an ordered list of subjects and an optional background. |
| `bfcl_v4` | Tool-use quality and streaming performance on a pinned BFCL subset. Request one concurrency or a grid of levels. |
| `replay` | Replays captured production requests and reports what the endpoint actually does with real traffic: errors, TTFT by input length, truncation, repetition, throughput, cache hits, and an optional LLM judge. The dataset can be a fixed file or a **rolling** one rebuilt from live gateway traffic, with every run pinned to — and recording — the exact build it replayed. |
| `functional_acceptance` | 56 pass/fail checks: streaming, tool calling, reasoning switches, structured output, sampling-parameter boundaries, auth, multimodal, request validation. Detects a bare engine vs a gateway and adjusts. [Catalog.](docs/functional-acceptance-checks.md) |
| `opencompass` | Academic accuracy: AIME 2025, GPQA-Diamond, IFEval, MMLU-Pro, HLE, LiveCodeBench, SimpleQA, LongBench v2. |
| `case_truncation` | Very long outputs, checked for truncation. |
| `agentic` | Multi-turn agent sessions under concurrent virtual users. |
| `hallucination`, `tool_call_success` | Replays one request many times and checks every answer. |

Some modules also display **card-normalized** throughput. LLMBench uses the
reported GPU count to scale supported legacy metrics to a common card count.

### Video generation

Use the same three modules for different asynchronous JSON APIs. Configure
[request templates and response mappings](docs/measurements.md#video-generation)
when creating the benchmark. The endpoint and model come from the submission.
The worker runs samples serially and reports mean latency for successful
requests (seconds), success rate and output pixel throughput (MPix/s).
It times generation locally, then reads the delivered MP4s with `ffprobe`.

Phanmovie V3 examples for [text](benchmarks/phanmovie-v3.yaml),
[frame pairs](benchmarks/phanmovie-frames-v1.yaml) and
[references](benchmarks/phanmovie-msr-v1.yaml) each use six samples.
[Prepare the two image ZIPs](bench/examples/README.md#video-image-datasets)
on shared storage before using the image examples. The single-prompt
[mock example](benchmarks/video-smoke-v1.yaml) returns no playable MP4,
so its pixel throughput is unavailable.

### Downloading generated videos

Submission owners and admins can find **Generated videos** below the measurement
points. LLMBench saves each URL in prompt order. The provider retains the files
and controls their expiration. The worker removes each temporary MP4 after inspection.

For pixel throughput, set `VIDEO_DOWNLOAD_BASE_URL` on the API and worker
to its trusted output directory, for example `http://router:8080/download/output/`.
The API can also stream files directly under that directory to the authenticated user.
Other links open in the browser. If any successful file cannot be measured,
latency and success rate remain available.

## Quickstart — one machine, no GPU

You need Docker (with Compose) and openssl.

```bash
git clone https://github.com/modelsphere/llm-bench && cd llm-bench
scripts/gen-prod-secrets.sh --env        # writes .env and prints the admin login
docker compose --profile mock up -d
```

This runs the released images; add `--build` to run the checkout instead. Open
<http://localhost:8080> and sign in with the email and password the script
printed. The `mock` profile runs a fake model: submit `http://mock-llm:8000/v1`,
model `mock`, to **perf-suite-v1**, and watch it go through every module in a
few minutes. The numbers mean nothing about any real model; the point is to see
the whole pipeline work. Drop `--profile mock` once you are benchmarking real
endpoints.

Nothing is downloaded while a benchmark runs: the image carries the tokenizer
the throughput modules size their prompts with.

**Datasets.** Check which inputs the selected module and task set require.
For the academic suites, fetch the public datasets into `dataset/` first:
`uv run --project platform/backend python scripts/fetch_academic_datasets.py`.
For replaying your own traffic, see [docs/replay-datasets.md](docs/replay-datasets.md).

## On Kubernetes

```bash
scripts/gen-prod-secrets.sh --out secrets.prod.yaml     # prints the admin login
helm upgrade --install llm-bench deploy/helm/llm-bench -n llm-bench --create-namespace -f secrets.prod.yaml
kubectl -n llm-bench port-forward svc/llm-bench-frontend 8080:80
```

Open <http://localhost:8080> and sign in with the admin the script printed.
[docs/deploying.md](docs/deploying.md) covers sizing, storage, the rolling
dataset collector, upgrades that don't kill running benchmarks, and backups.

## Used by LLM AutoTune

[LLM AutoTune](https://github.com/modelsphere/llm-autotune) searches for better
serving configurations by launching them and measuring each one here. It talks
to LLMBench as a **service account** — seeded by the deployment, able to manage
only the benchmarks it created. Setup is two values, one on each side:
[Connecting LLM AutoTune](docs/deploying.md#connecting-llm-autotune). What it
depends on is written down in [docs/api/for-autotune.md](docs/api/for-autotune.md).

To see both working together, LLM AutoTune's
[quickstart](https://github.com/modelsphere/llm-autotune#quickstart--both-platforms-no-gpus)
installs this platform and AutoTune on one Kubernetes cluster, connects them,
and runs a demo campaign, in one command and without GPUs.

## Documentation

| | |
|---|---|
| [docs/platform-architecture.md](docs/platform-architecture.md) | How it fits together: API, worker, crash recovery, scoring, datasets |
| [docs/deploying.md](docs/deploying.md) | Helm install, operations, upgrades |
| [docs/replay-datasets.md](docs/replay-datasets.md) | Rolling replay datasets, end to end |
| [docs/functional-acceptance-checks.md](docs/functional-acceptance-checks.md) | The 56 checks |
| [docs/api/for-autotune.md](docs/api/for-autotune.md) | The contract another platform relies on |
| [platform/README.md](platform/README.md) | Developer guide and API reference |

## Layout

```text
bench/        the benchmark modules and the tests they drive (a plain library)
benchmarks/   benchmark definitions; perf-suite-v1 is seeded on install
platform/     backend/ (FastAPI + Dramatiq worker), frontend/ (Vue), cli.py
deploy/helm/  the Helm chart
scripts/      dataset fetching and conversion, secrets, operations
tests/        module tests, run against a mock server — no GPU, no network
docs/
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## License

[Apache License 2.0](LICENSE).
