"""Check the installed data and optional integration identities without sending inference."""
import json
import os
import urllib.request

from bench.replay_test.dataset_feed import check_dataset, resolve_frozen
from bench.tests.functional.opencompass import _DEFAULT_DATA_DIR, _load_ifeval


EXAMPLES = "/app/bench/examples"
QUESTIONS = EXAMPLES + "/quick"


def get(path, key=None):
    headers = {"Authorization": "Bearer " + key} if key else {}
    request = urllib.request.Request(os.environ["FRONTEND"] + path, headers=headers)
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.load(response)

if get("/health").get("status") != "ok":
    raise SystemExit("LLMBench health check failed")

sample = resolve_frozen(EXAMPLES + "/frozen", "quick-replay-v1")
if (not sample or sample.records != 12 or sample.origin != "builtin"
        or check_dataset(sample.path, compressed=False) != (12, sample.sha256)):
    raise SystemExit("Bundled replay dataset missing or corrupt")
short = _load_ifeval(QUESTIONS, 0)
full = _load_ifeval(_DEFAULT_DATA_DIR, 0)
if len(full) != 541 or len(short) != 6 or any(row not in full for row in short):
    raise SystemExit("Incomplete IFEval dataset or invalid quick subset")
print("Bundled replay and IFEval datasets verified")

key = os.environ.get("SERVICE_API_KEY")
if "SERVICE_USERNAME" in os.environ:
    if not key:
        raise SystemExit("Empty LLMBench service key")
    user = get("/auth/me", key)
    if user["role"] != "service" or user["username"] != os.environ["SERVICE_USERNAME"]:
        raise SystemExit("Unexpected LLMBench service account")
    if get("/benchmarks/perf-suite-v1", key)["status"] != "active":
        raise SystemExit("Starter benchmark is not active")
    quick = get("/benchmarks/bench-quick-v1", key)
    modules = quick["modules"]
    if quick["status"] != "active" or [m["module_name"] for m in modules] != [
        "replay", "perf_guidellm_sweep", "opencompass"
    ]:
        raise SystemExit("Unexpected quick benchmark configuration")
    datasets = get("/replay-datasets/frozen", key)["frozen"]
    replay = modules[0]["params_json"]
    linked = next((d for d in datasets if d["path"] == sample.path), None)
    if (not linked or linked["origin"] != "builtin" or linked["records"] != 12
            or linked["sha256"] != sample.sha256 or quick["name"] not in linked["used_by"]
            or replay["dataset_path"] != sample.path or replay["dataset_source"] != "fixed"):
        raise SystemExit("Quick replay dataset is missing or not linked")
    quality = modules[2]["params_json"]
    if quality["dataset_dir"] != QUESTIONS or quality["selected_benchmarks"] != ["ifeval"]:
        raise SystemExit("Quick benchmark does not reference the expected IFEval subset")
    print("Quick benchmark and dataset references verified")
if "BOOTSTRAP_CONSOLE_USERNAME" in os.environ:
    user = get("/auth/me", os.environ["BOOTSTRAP_CONSOLE_API_KEY"])
    if user["username"] != os.environ["BOOTSTRAP_CONSOLE_USERNAME"]:
        raise SystemExit("Unexpected Console account")
print("LLMBench checks passed")
