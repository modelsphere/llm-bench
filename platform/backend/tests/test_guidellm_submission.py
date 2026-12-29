"""Exercise the sealed queue inputs all the way down to GuideLLM's load settings."""

import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.benchmarks import _validate_module_params
from app.core.execution import SnapshotError, submitted_modules
from bench import probe_runner
from bench.modules import get_module
from bench.modules.base import EndpointConfig
from bench.tests import b_realworld
from test_execution_snapshot import make_bench, submit
from test_replay_measurement import seal


def _queue(monkeypatch, name, params):
    bench = make_bench((name, params))
    bench.modules[0].weight = 0
    bench.measurement_only = True
    seal(bench)
    return submit(monkeypatch, bench, expected_benchmark_digest=bench.sealed_digest,
                  expected_measurement_only=True)


@pytest.mark.parametrize("mode", ["fixed", "grid", "auto"])
@pytest.mark.parametrize("per_slot", [None, 10])
def test_cli_environment_cannot_override_queued_load(monkeypatch, tmp_path, mode, per_slot):
    name = "perf_guidellm" if mode == "fixed" else "perf_guidellm_sweep"
    params = dict(input_tokens=41, output_tokens=17, max_seconds=10.9,
                  request_timeout=5.8, warmup_seconds=0.5, requests_per_concurrency=per_slot)
    if mode == "fixed":
        params["concurrency"] = 2
    else:
        params.update(search_mode=mode, concurrencies="2,4")
    monkeypatch.setenv("PROCESSOR_PATH", "org/submitted")
    sub, runs = _queue(monkeypatch, name, params)
    params["input_tokens"] = 99
    monkeypatch.setenv("PROCESSOR_PATH", "org/changed")
    monkeypatch.setenv("REALWORLD_PROFILE", "poisson")
    monkeypatch.setenv("REALWORLD_TEST_ROUNDS", "3")
    monkeypatch.setenv("REALWORLD_TEST_REQUESTS_PER_CONCURRENCY", "7")
    monkeypatch.setenv("REALWORLD_TEST_RAMPUP", "110")
    monkeypatch.setenv("REALWORLD_TEST_PROMPT_TOKENS", "99")
    dataset = tmp_path / "sharegpt.json"
    dataset.write_text("[]")
    monkeypatch.setattr(b_realworld, "_DEFAULT_SHAREGPT_DATASET_PATH", str(dataset))
    captured = []

    def inspect(self, **_):
        captured.append((self._make_config(), self.ROUNDS, self.processor_path))
        return SimpleNamespace(metrics=None)

    monkeypatch.setattr(b_realworld.RealWorldTest, "run", inspect)
    module, = submitted_modules(sub, runs)
    cls = get_module(name)
    p = cls.ParamsSchema(**module.params_json)
    if mode == "auto":
        # Execute the child entry point without starting a subprocess or load generator.
        cfg = dict(p.model_dump(), concurrency=2, deadline_seconds=40, api_url="http://test",
                   model="m", output_dir=str(tmp_path), result_path=str(tmp_path / "result.json"))
        config = tmp_path / "probe.json"
        config.write_text(json.dumps(cfg))
        monkeypatch.setattr(probe_runner, "_start_watchdogs", lambda _: None)
        assert probe_runner.main(["probe", str(config)]) == 0
    else:
        cls().run(EndpointConfig(api_url="http://test", model="m"), p, str(tmp_path))
    (cfg, rounds, processor), = captured
    assert processor == "org/submitted"
    assert (cfg.profile, rounds, cfg.dataset_name) == ("concurrent", 1, "random")
    assert (cfg.prompt_tokens, cfg.output_tokens, cfg.max_seconds, cfg.timeout) == (41, 17, 10.9, 5.8)
    assert cfg.rate == ([2, 4] if mode == "grid" else [2])
    if per_slot is None:
        assert cfg.max_requests_per_level is None
        assert cfg.warmup == {"value": 0.5, "mode": "duration"}
        assert cfg.rampup == 30
    else:
        assert cfg.max_requests_per_level == [int(c * per_slot) for c in cfg.rate]
        assert cfg.warmup == {"percent": 0.1, "mode": "requests"}
        assert cfg.rampup == 0
    assert b_realworld.RealWorldTest("http://test", "m", "", str(tmp_path)).PROFILE == "poisson"


@pytest.mark.parametrize("name", ["perf_guidellm", "perf_guidellm_sweep"])
def test_unsupported_file_fails_before_queue_even_when_worker_mount_is_missing(monkeypatch, name):
    schema = get_module(name).ParamsSchema.model_json_schema()
    assert schema["properties"]["dataset_path"].get("x-visible-when-set")
    params = {"dataset_path": "/not-mounted/sharegpt.json"}
    with pytest.raises(HTTPException, match="dataset_path") as exc:
        _validate_module_params(name, params, order_index=0)
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, make_bench((name, params)))
    assert exc.value.status_code == 409


@pytest.mark.parametrize("name", ["perf_guidellm", "perf_guidellm_sweep"])
def test_worker_cannot_change_shared_load_code_after_sealing(monkeypatch, tmp_path, name):
    cls = get_module(name)
    sources = cls.measurement_sources
    assert {"b_realworld.py", "guidellm_args.py"} <= {s.name for s in sources}
    sub, runs = _queue(monkeypatch, name, {})
    changed = tmp_path / "b_realworld.py"
    changed.write_text("# changed worker")
    monkeypatch.setattr(cls, "measurement_sources", tuple(
        changed if s.name == changed.name else s for s in sources
    ))
    with pytest.raises(SnapshotError, match="measurement implementation changed"):
        submitted_modules(sub, runs)


@pytest.mark.parametrize("name", ["perf_guidellm", "perf_guidellm_sweep"])
def test_explicit_processor_wins_and_changing_default_invalidates_seal(monkeypatch, name):
    monkeypatch.setenv("PROCESSOR_PATH", "org/initial")
    bench = seal(make_bench((name, {})))
    monkeypatch.setenv("PROCESSOR_PATH", "org/new-default")
    with pytest.raises(HTTPException) as exc:
        submit(monkeypatch, bench)
    assert exc.value.status_code == 409

    explicit = seal(make_bench((name, {"processor_path": "org/explicit"})))
    monkeypatch.setenv("PROCESSOR_PATH", "org/changed")
    sub, runs = submit(monkeypatch, explicit)
    assert submitted_modules(sub, runs)[0].params_json["processor_path"] == "org/explicit"
