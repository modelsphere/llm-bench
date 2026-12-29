"""A disabled check should never generate traffic, including detection probes."""

from threading import Event
from unittest.mock import MagicMock

import pytest

from bench.tests.functional import functional_acceptance as functional


def suite(monkeypatch, enabled=(), **overrides):
    settings = dict(
        api_url="http://mock.invalid/v1",
        model="mock",
        api_key="",
        backend_style="direct",
        thinking_off_fields='{"thinking":false}',
        multimodal="on",
        skip_tests=sorted(functional.CATALOG_KEYS - set(enabled)),
    )
    test = functional.FunctionalAcceptanceTest(**{**settings, **overrides})
    test.c.chat = MagicMock(return_value=(400, {}, 0.01))
    monkeypatch.setattr(functional, "quadrant_png_b64", lambda: "unused")
    monkeypatch.setattr(functional.time, "sleep", lambda *args: None)
    return test


def test_all_disabled_skips_detection_and_leaves_no_scores(monkeypatch):
    test = suite(
        monkeypatch, backend_style="auto", thinking_off_fields="", multimodal="auto"
    )
    for method in ["_detect_backend", "_probe_thinking_switch", "_detect_multimodal"]:
        monkeypatch.setattr(
            test, method, lambda: pytest.fail("unexpected detection request")
        )
    metrics = test.run()["metrics"]
    test.c.chat.assert_not_called()
    assert metrics["tests_executed"] == 0
    assert metrics["tests_skipped"] == len(functional.CATALOG_KEYS)
    assert set(metrics["skip_reasons"].values()) == {"configured"}
    assert not functional.CATALOG_KEYS.intersection(metrics)


@pytest.mark.parametrize("key", sorted(functional.CATALOG_KEYS))
def test_only_selected_check_can_send_requests(monkeypatch, key):
    test = suite(monkeypatch, [key])
    result = test.run()
    metrics = result["metrics"]
    assert len(result["results"]) == len(functional.CATALOG_KEYS)
    assert metrics["tests_executed"] == 1
    assert set(metrics["skipped_checks"]) == functional.CATALOG_KEYS - {key}
    assert test.c.chat.call_count == (
        2 if key in {"d06_cache_hit", "t15_idempotency_seed"} else 1
    )


@pytest.mark.parametrize("vision", ["auto", "on", "off"])
def test_no_image_probe_when_vision_checks_are_disabled(monkeypatch, vision):
    test = suite(monkeypatch, ["d01_basic_nostream"], multimodal=vision)
    monkeypatch.setattr(
        test, "_detect_multimodal", lambda: pytest.fail("unexpected vision probe")
    )
    test.run()
    assert test.c.chat.call_count == 1


def test_resolved_modes_and_runtime_skip_are_recorded(monkeypatch):
    test = suite(
        monkeypatch, ["d05_multimodal"], multimodal="auto", backend_style="auto"
    )
    monkeypatch.setattr(test, "_detect_backend", lambda: ("direct", "synthetic engine"))
    monkeypatch.setattr(
        test, "_detect_multimodal", lambda: (False, "image probe → HTTP 400")
    )
    metrics = test.run()["metrics"]
    test.c.chat.assert_not_called()
    assert metrics["skip_reasons"]["d05_multimodal"] == "vision_unavailable"
    assert metrics["runtime"]["backend"] == "direct"
    assert metrics["runtime"]["backend_reason"] == "synthetic engine"
    assert metrics["runtime"]["multimodal"] is False
    assert "400" in metrics["runtime"]["multimodal_reason"]


def test_cancelled_suites_issue_no_requests(monkeypatch):
    event = Event()
    event.set()
    test = suite(monkeypatch, functional.CATALOG_KEYS, cancel_event=event)
    assert test.run()["metrics"]["tests_total"] == 0
    test.c.chat.assert_not_called()


def test_no_execution_has_no_native_pass_or_measured_rate(monkeypatch):
    from bench.modules import get_module
    from bench.modules.base import ModuleResult
    from bench.modules.evaluator import evaluate

    settings = suite(monkeypatch)
    raw = settings.run()["metrics"]
    cls = get_module("functional_acceptance")
    assert evaluate(raw, cls.descriptor()["default_metric_configs"]) == (0.0, False)
    params = cls.ParamsSchema(skip_tests=settings.skip_tests)
    point = cls.measurement_provider(params, ModuleResult(metrics=raw)).points[0]
    rate = next(r for r in point.readings if r.id == "functional_acceptance.pass_rate")
    assert rate.value is None and rate.reason == "no_samples"


def test_unknown_family_needs_no_detection_for_basic_only(monkeypatch):
    test = suite(monkeypatch, ["d01_basic_nostream"], thinking_off_fields="")
    monkeypatch.setattr(
        test, "_probe_thinking_switch", lambda: pytest.fail("unexpected thinking probe")
    )
    assert test.run()["metrics"]["runtime"]["thinking_source"] == "unused"


def test_no_traffic_between_cache_queries_after_cancel(monkeypatch):
    cancel = Event()
    test = suite(monkeypatch, ["d06_cache_hit"], cancel_event=cancel)

    def first(*args, **kw):
        cancel.set()
        return 200, "", 0.01

    test.c.chat.side_effect = first
    test.run()
    assert test.c.chat.call_count == 1
