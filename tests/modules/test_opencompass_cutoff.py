"""Cut-off replies (model failures) and failed requests (infrastructure
failures) are counted apart per benchmark, and a cut-off reply can be scored
as wrong outright instead of being graded on its reasoning."""
from unittest.mock import patch

from bench.modules import get_module
from bench.modules.base import EndpointConfig, ModuleResult
from bench.tests.functional import opencompass as oc


def _fake_chat(replies):
    """Each call takes the next (text, finish_reason) or raises it."""
    it = iter(replies)

    def chat(api_url, model, api_key, msgs, **kwargs):
        text, finish = next(it)
        if isinstance(text, Exception):
            raise text
        return text, {"finish_reason": finish, "completion_tokens": 10, "total_ms": 1000.0}

    return chat


def _run(replies, *, cutoff_scores_zero):
    items = [{"answer": "A"} for _ in replies]
    token = oc._CUTOFF_SCORES_ZERO.set(cutoff_scores_zero)
    try:
        with patch.object(oc, "_chat_complete", side_effect=_fake_chat(replies)):
            return oc._run_benchmark(
                "toy", items, lambda item: [{"role": "user", "content": "q"}],
                lambda response, item: "A" in response,
                "http://x/v1", "m", "", max_workers=1, request_timeout=5,
            )
    finally:
        oc._CUTOFF_SCORES_ZERO.reset(token)


REPLIES = [
    ("A", "stop"),                         # right
    ("thinking ... maybe A ...", "length"),  # cut off; its reasoning mentions A
    ("B", "stop"),                         # wrong
    (RuntimeError("HTTP 400"), None),       # request failed
]


def test_rates_are_counted_apart():
    r = _run(REPLIES, cutoff_scores_zero=False)
    assert r["cutoff_samples"] == 1 and r["cutoff_rate"] == 0.25
    assert r["failed_requests"] == 1 and r["failed_request_rate"] == 0.25


def test_cut_off_reply_is_graded_on_its_text_by_default():
    assert _run(REPLIES, cutoff_scores_zero=False)["correct_samples"] == 2


def test_cut_off_reply_scores_zero_when_asked():
    r = _run(REPLIES, cutoff_scores_zero=True)
    assert r["correct_samples"] == 1
    assert r["cutoff_rate"] == 0.25 and r["cutoff_scores_zero"] is True


def test_module_flattens_rates_and_fails_on_infra_share():
    cls = get_module("opencompass")
    suite = {
        "scores": {"gpqa_diamond": 0.8, "longbench_v2": 0.5},
        "cutoff_rate": {"gpqa_diamond": 0.1, "longbench_v2": 0.12},
        "failed_request_rate": {"gpqa_diamond": 0.0, "longbench_v2": 0.044},
        "perf": {},
    }

    class FakeTest:
        def __init__(self, **kwargs):
            assert kwargs["cutoff_scores_zero"] is True

        def run(self):
            return type("R", (), {"metrics": dict(suite)})()

    with patch("bench.tests.functional.opencompass.OpenCompassTest", FakeTest):
        ok = cls().run(EndpointConfig("http://x/v1", "m"),
                       cls.ParamsSchema(cutoff_scores_zero=True, max_failed_request_rate=0.05), "/tmp/oc-test")
        bad = cls().run(EndpointConfig("http://x/v1", "m"),
                        cls.ParamsSchema(cutoff_scores_zero=True, max_failed_request_rate=0.02), "/tmp/oc-test")
    assert isinstance(ok, ModuleResult) and ok.error is None
    assert ok.metrics["cutoff_rate_longbench_v2"] == 0.12
    assert ok.metrics["failed_request_rate_longbench_v2"] == 0.044
    assert bad.error and "longbench_v2 4.4%" in bad.error
    assert bad.metrics["longbench_v2"] == 0.5
