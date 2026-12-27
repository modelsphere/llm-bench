"""HTTP contract, freeze and replay capabilities without a GPU or broker."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from llm_metric_schema import MetricCatalog, MetricRef, ModuleMetrics

from app.api import benchmarks, modules
from app.core.execution import SnapshotError, definition, definition_digest
from app.core.metric_catalog import snapshot
from app.db.models import UserRole
from app.main import request_validation_error
from bench.modules import MODULE_REGISTRY
from bench.modules.catalog import build_catalog
from test_execution_snapshot import make_bench, submit

PREVIEW = "/benchmarks/admin/benchmarks/metric-preview"
SEAL = "/benchmarks/admin/benchmarks/17/seal"
SECRET = "judge-key-never-public"


def make_pair():
    return make_bench(
        ("replay", {"concurrency": 4}),
        (
            "replay",
            {
                "schedule": "timed",
                "judge_enable": True,
                "judge_api_url": "https://example.invalid",
                "judge_model": "judge",
                "judge_api_key": SECRET,
            },
        ),
    )


def draft(bench):
    return {
        "modules": [
            dict(
                module_name=m.module_name,
                params_json=m.params_json,
                weight=0,
                order_index=m.order_index,
            )
            for m in bench.modules
        ]
    }


def catalog_api():
    bench = make_pair()
    bench.name = "Replay pair"
    bench.created_at = datetime.now(timezone.utc)
    bench.description = ""
    bench.created_by_user_id = 1
    session = MagicMock()
    session.execute = AsyncMock(
        return_value=SimpleNamespace(scalar_one_or_none=lambda: bench)
    )
    session.commit = AsyncMock()
    user = SimpleNamespace(id=1, role=UserRole.SERVICE)
    app = FastAPI()
    app.include_router(benchmarks.router)
    app.add_exception_handler(RequestValidationError, request_validation_error)
    app.dependency_overrides[benchmarks.get_async_session] = lambda: session
    app.dependency_overrides[benchmarks.get_current_user] = lambda: user
    return TestClient(app), bench, session, user


@pytest.fixture
def api():
    return catalog_api()


def test_preview_and_seal_match_and_are_frozen(api, monkeypatch):
    client, bench, session, _ = api
    response = client.post(PREVIEW, json=draft(bench))
    assert response.status_code == 200, response.text
    assert SECRET not in response.text and "judge_api_url" not in response.text
    session.add.assert_not_called()
    session.commit.assert_not_awaited()
    preview = response.json()
    cat = MetricCatalog.model_validate(preview["metric_catalog"])
    first, second = cat.instances
    assert [first.instance, second.instance] == ["replay", "replay#2"]
    assert first.benchmark_module_id is second.benchmark_module_id is None
    ids1, ids2 = ({cap.id for cap in i.capabilities} for i in cat.instances)
    assert "output_token_rate" in ids1 - ids2
    assert {
        "schedule_lag",
        "equivalent_token_rate",
        "judge_good_acc_rate",
    } <= ids2 - ids1
    ref = MetricRef(instance="replay", id="ttft", stat="p99")
    cat.resolve(ref)
    with pytest.raises(ValueError, match="stat"):
        cat.resolve(
            ref.model_copy(update={"dimensions": {"input_length_bucket": "32k_64k"}})
        )
    params = dict(
        expected_config_hash="original",
        expected_preview_digest=preview["preview_digest"],
    )
    bench.modules[0].params_json["concurrency"] = 8
    assert client.put(SEAL, params=params).status_code == 409
    assert not bench.sealed_digest and not bench.metric_catalog_json
    bench.modules[0].params_json["concurrency"] = 4
    response = client.put(SEAL, params=params)
    assert response.status_code == 200, response.text
    held = response.json()
    assert SECRET not in json.dumps(bench.metric_catalog_json)
    assert [m["benchmark_module_id"] for m in held["metric_catalog"]["instances"]] == [
        100,
        101,
    ]
    sub, _ = submit(monkeypatch, bench, expected_benchmark_digest=held["sealed_digest"])
    assert (
        sub.execution_snapshot_json["metric_catalog_digest"]
        == held["metric_catalog_digest"]
    )
    monkeypatch.setattr(
        MODULE_REGISTRY["replay"],
        "metric_provider",
        staticmethod(lambda p: ModuleMetrics(capabilities=[])),
    )
    assert (
        client.put(SEAL, params=params).json()["metric_catalog"]
        == held["metric_catalog"]
    )
    bench.modules.reverse()
    monkeypatch.delitem(MODULE_REGISTRY, "replay")
    historical = client.get("/benchmarks/sample")
    assert SECRET not in historical.text
    assert historical.json()["metric_catalog"] == held["metric_catalog"]


def test_legacy_seal_and_catalog_integrity(api):
    client, bench, _, _ = api
    old = definition(bench)
    assert "metric_catalog_digest" not in old
    bench.sealed_digest = definition_digest(old)
    assert (
        client.put(SEAL, params={"expected_config_hash": "original"}).json()[
            "metric_catalog"
        ]
        is None
    )
    assert definition(bench) == old
    bench.metric_catalog_json = snapshot(bench.modules)
    bench.metric_catalog_json["catalog"]["instances"][0]["capabilities"] = []
    with pytest.raises(SnapshotError, match="catalog"):
        definition(bench)


def test_preview_sanitizes_param_errors_and_requires_permission(api):
    client, bench, session, user = api
    data = draft(bench)
    data["modules"][1]["params_json"]["steady_state_only"] = True
    invalid = client.post(PREVIEW, json=data)
    assert invalid.status_code == 422 and SECRET not in invalid.text
    data["modules"][1].pop("weight")
    invalid = client.post(PREVIEW, json=data)
    assert invalid.status_code == 422 and SECRET not in invalid.text
    session.commit.assert_not_awaited()
    data = draft(bench)
    user.role = UserRole.USER
    assert client.post(PREVIEW, json=data).status_code == 403


def test_descriptor_defaults_unknown_empty_and_effective_params(monkeypatch):
    def describe(name):
        return modules._to_descriptor(
            SimpleNamespace(name=name, display_name=name, description="")
        )

    assert describe("agentic").capabilities
    with monkeypatch.context() as patch:
        patch.setattr(MODULE_REGISTRY["agentic"], "metric_provider", None)
        assert describe("agentic").capabilities is None
    replay = describe("replay")
    assert replay.metrics_schema["metrics_descriptors"] and replay.capabilities
    assert "equivalent_token_rate" not in [c.id for c in replay.capabilities]
    timed = make_pair().modules[1]
    timed.params_json["judge_sample_rate"] = 0
    capabilities = build_catalog([timed]).instances[0].capabilities
    assert all(not c.id.startswith("judge_") for c in capabilities)
    closed = make_bench(("replay", {"steady_state_only": True})).modules
    assert build_catalog(closed).resolve(
        MetricRef(
            instance="replay",
            id="output_token_rate",
            dimensions={"window": "steady_state"},
        )
    )
    monkeypatch.setattr(
        MODULE_REGISTRY["replay"],
        "metric_provider",
        staticmethod(lambda p: ModuleMetrics(capabilities=[])),
    )
    assert describe("replay").capabilities == []


def test_offline_author_example_matches_worker(monkeypatch, tmp_path):
    from bench.examples.measurements import ExactMatch, example
    from test_scan_measurements import exercise

    monkeypatch.setitem(MODULE_REGISTRY, ExactMatch.name, ExactMatch)
    descriptor = ExactMatch.descriptor()
    assert [c["id"] for c in descriptor["capabilities"]] == ["accuracy", "example_match.cases"]

    def check(**config):
        detail = exercise(monkeypatch, tmp_path, ExactMatch.name, config, only=True)
        assert detail["status"] == "done" and detail["passed"] is None
        payload = detail["runs"][0]["measurement"]
        assert payload == example(**config).payload()
        return payload["points"]

    fixed = check(concurrency=4)
    assert len(fixed) == 1 and fixed[0]["axes"] == {"concurrency": 4}
    assert [r["id"] for r in fixed[0]["readings"]] == ["accuracy", "example_match.cases"]
    grid = check(levels=[1, 2], collect_timing=True)
    assert [p["axes"] for p in grid] == [{"concurrency": 1}, {"concurrency": 2}]
    assert grid[0]["readings"][-1]["value"] == 42.0
    assert grid[1]["readings"][-1] == {
        "id": "ttft", "stat": "mean", "value": None, "reason": "no_stream_timing",
    }
    with pytest.raises(ValueError, match="grid levels must strictly increase"):
        example(levels=[2, 1])


def test_undefined_extension_names_the_missing_definition_locally(monkeypatch):
    from bench.examples.measurements import ExactMatch, example

    monkeypatch.setitem(MODULE_REGISTRY, ExactMatch.name, ExactMatch)
    monkeypatch.setattr(ExactMatch, "metric_definitions", ())
    with pytest.raises(ValueError, match=r"undefined metric example_match\.cases"):
        example()
