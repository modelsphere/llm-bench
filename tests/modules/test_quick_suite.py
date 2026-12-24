"""Exercise the actual starter YAML through all three module runners."""
from pathlib import Path

import pytest
import yaml

from bench.modules import get_module
from bench.replay_test import dataset_feed

ROOT = Path(__file__).resolve().parents[2]


def _modules():
    doc = yaml.safe_load((ROOT / "benchmarks/bench-quick-v1.yaml").read_text())
    assert [m["module_name"] for m in doc["modules"]] == [
        "replay", "perf_guidellm_sweep", "opencompass",
    ]
    return doc["modules"]


def test_quick_dataset_matches_catalog_metadata():
    replay, _, quality = _modules()
    params = replay["params"]
    path = ROOT / params["dataset_path"]
    frozen = dataset_feed.resolve_frozen(path.parent, "quick-replay-v1")
    assert frozen.origin == "builtin" and frozen.path == str(path)
    assert frozen.records == 12 == params["max_samples"]
    assert dataset_feed.check_dataset(path, compressed=False) == (frozen.records, frozen.sha256)
    assert path.stat().st_size == frozen.bytes
    assert quality["params"]["selected_benchmarks"] == ["ifeval"]


@pytest.mark.integration
def test_quick_end_to_end(mock_endpoint, tmp_path, monkeypatch):
    monkeypatch.chdir(ROOT)
    metrics = {}
    for module in _modules():
        name = module["module_name"]
        cls = get_module(name)
        params = cls.ParamsSchema(**module["params"])
        result = cls().run(mock_endpoint, params, str(tmp_path / name))
        assert not result.error, (name, result.error)
        metrics[name] = result.metrics
    from bench.modules.evaluator import evaluate

    for module in _modules():
        values = metrics[module["module_name"]]
        score, passed = evaluate(values, module["metric_configs"])
        assert passed and 0 <= score <= 1
    assert metrics["replay"]["total_requests"] == 12
    assert metrics["replay"]["uptime"] == 1
    for key in ("c1", "c4"):
        assert metrics["perf_guidellm_sweep"][key]["output_tps_mean"] > 0
    quality = metrics["opencompass"]
    assert quality["details"]["ifeval"]["total"] == 6
    assert quality["failed_request_rate_ifeval"] == 0
    assert 0 <= quality["ifeval"] <= 1


def test_missing_quick_questions_cannot_yield_an_empty_success(mock_endpoint, tmp_path):
    cls = get_module("opencompass")
    params = cls.ParamsSchema(**{**_modules()[-1]["params"], "dataset_dir": str(tmp_path)})
    result = cls().run(mock_endpoint, params, str(tmp_path / "results"))
    assert result.error and "ifeval" in result.error


def test_image_ifeval_fallback_never_shadows_an_existing_set(tmp_path, monkeypatch):
    from bench.tests.functional import opencompass as oc

    monkeypatch.setattr(oc, "_REPO_ROOT", tmp_path)
    data = tmp_path / "mounted"
    monkeypatch.setattr(oc, "_DEFAULT_DATA_DIR", str(data))
    for folder, key in [(tmp_path / "bundled", 1), (data, 2)]:
        path = folder / "ifeval/input_data.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('{"key": %s}\n' % key)
        assert oc._load_ifeval(str(data), 1)[0]["key"] == key
    with pytest.raises(FileNotFoundError):
        oc._load_ifeval(str(tmp_path / "explicit"), 1)
