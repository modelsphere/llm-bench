# Example datasets

Use these inputs to check a fresh deployment. They are too small to compare
production models. All examples are synthetic except the six IFEval questions.

| File | Used by | What it is |
|---|---|---|
| `hallucination.json` | `hallucination` | A question answerable only from the document it comes with |
| `tool_call.json` | `tool_call_success` | A request with one tool that the answer needs |
| `replay-smoke.jsonl` | `replay` (fixed source) | 20 short requests in the replay format |
| `frozen/quick-replay-v1.jsonl` | `bench-quick-v1` replay | 12 synthetic English and Chinese requests, including three multi-turn conversations |
| `quick/ifeval/input_data.jsonl` | `bench-quick-v1` OpenCompass | Six fixed, locally graded prompts from [Google IFEval](../../NOTICE) |

The frozen sample includes a metadata file with the record count and SHA-256.
It is visible in Replay Datasets even without a datasets volume. Keep both
files together. Use a new name and version when changing the payload.

`model` in each request is replaced with the model under test at run time.

For real measurements, point the modules at your own data: a captured request
for the two probes (`dataset_path`), and a replay file or a rolling collection
profile for `replay` — see `docs/replay-datasets.md`. The backend image includes the
full IFEval input file. See [deployment](../../docs/deploying.md) for how to
supply additional academic datasets.
