# Example datasets

The three modules below include small, hand-written smoke inputs. They
verify that a request reaches the endpoint and the module collects a result.
Use a representative workload before drawing performance conclusions.

The backend image includes the dependencies. For a local Python environment,
run `uv sync --frozen --project platform/backend` from the project root.
The tool-call probe requires `jsonschema` and `referencing` before it can
start sending requests. It validates arguments without executing tools.

| File | Used by | What it is |
|---|---|---|
| `hallucination.json` | `hallucination` | A question answerable only from the document it comes with |
| `tool_call.json` | `tool_call_success` | A request with one tool that the answer needs |
| `replay-smoke.jsonl` | `replay` (fixed source) | 20 short requests in the replay format |

`model` in each request is replaced with the model under test at run time.

For real measurements, point the modules at your own data. Use a captured request
for the two probes (`dataset_path`), and a replay file or a rolling collection
profile for `replay` — see `docs/replay-datasets.md`. The academic suites
behind `opencompass` are public and fetched with
`scripts/fetch_academic_datasets.py`.
