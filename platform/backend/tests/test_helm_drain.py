"""Exercise the packaged pre-delete hook against an in-memory API stub."""

import runpy
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError

import pytest

SCRIPT = (Path(__file__).resolve().parents[3]
          / "deploy/helm/llm-bench/files/drain_workers.py")


@pytest.fixture
def hook(monkeypatch):
    drain = runpy.run_path(str(SCRIPT))["drain"]
    request = Mock()
    monkeypatch.setitem(drain.__globals__, "request", request)
    monkeypatch.setitem(drain.__globals__, "time", Mock())
    return drain, request


def test_scale_then_wait_for_terminating_pods(hook):
    drain, request = hook
    request.side_effect = [
        {"metadata": {"annotations": {"meta.helm.sh/release-name": "bench"},
                      "resourceVersion": "13"}, "spec": {"replicas": 1}},
        {},
        {"items": [{"metadata": {"deletionTimestamp": "now"}}]},
        {"items": []},
    ]
    drain("unit", "bench", "bench-worker", "instance=bench,component=worker")
    before, scale, waiting, empty = request.call_args_list
    assert before.args == ("/apis/apps/v1/namespaces/unit/deployments/bench-worker",)
    assert scale.args == (before.args[0] + "/scale",
                          {"metadata": {"resourceVersion": "13"}, "spec": {"replicas": 0}})
    assert waiting == empty
    assert waiting.args[0] == (
        "/api/v1/namespaces/unit/pods?labelSelector=instance%3Dbench%2Ccomponent%3Dworker"
    )


def test_draining_checks_release_ownership(hook):
    drain, request = hook
    request.return_value = {"metadata": {"annotations": {"meta.helm.sh/release-name": "foreign"}}}
    with pytest.raises(RuntimeError, match="another release"):
        drain("unit", "bench", "bench-worker", "component=worker")
    assert request.call_count == 1


def test_only_missing_deployment_is_ignored_on_partial_install(hook):
    drain, request = hook
    request.side_effect = [HTTPError("", 404, "", {}, None), {"items": []},
                           HTTPError("", 403, "", {}, None)]
    drain("unit", "bench", "bench-worker", "component=worker")
    with pytest.raises(HTTPError):
        drain("unit", "bench", "bench-worker", "component=worker")
