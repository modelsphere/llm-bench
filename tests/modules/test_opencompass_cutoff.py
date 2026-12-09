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


class _Refused(Exception):
    """What _chat_complete raises for an HTTP error: the body text, and a response."""

    def __init__(self, text, status):
        super().__init__(text)
        self.response = type("R", (), {"status_code": status})()


OVERFLOW = (
    '400 Bad Request: {{"object":"error","message":"Requested token count exceeds the '
    "model's maximum context length of 1000 tokens. You requested a total of 1300 tokens: "
    '{prompt} tokens from the input messages and 300 tokens for the completion."}}'
)


def test_a_prompt_longer_than_the_window_is_shortened_and_sent_again():
    fits = []

    def build(item, fit=1.0):
        fits.append(fit)
        return [{"role": "user", "content": "q"}]

    calls = iter([_Refused(OVERFLOW.format(prompt=1000), 400), ("A", "stop")])

    def chat(*args, **kwargs):
        reply = next(calls)
        if isinstance(reply, Exception):
            raise reply
        return reply[0], {"finish_reason": reply[1], "completion_tokens": 1, "total_ms": 1.0}

    with patch.object(oc, "_chat_complete", side_effect=chat):
        r = oc._run_benchmark(
            "toy", [{"answer": "A"}], build, lambda response, item: "A" in response,
            "http://x/v1", "m", "", max_workers=1, request_timeout=5, max_tokens=300,
        )
    # room = 1000 - 300 - 256 = 444 of the 1000 the server counted, with 2% to spare
    assert fits[0] == 1.0 and abs(fits[1] - 0.98 * 444 / 1000) < 1e-9
    assert r["failed_requests"] == 0 and r["refit_samples"] == 1 and r["correct_samples"] == 1


def test_other_refusals_and_builders_without_fit_are_not_retried():
    def chat(*args, **kwargs):
        raise _Refused(OVERFLOW.format(prompt=1000), 400)

    with patch.object(oc, "_chat_complete", side_effect=chat) as sent:
        r = oc._run_benchmark(
            "toy", [{"answer": "A"}], lambda item: [{"role": "user", "content": "q"}],
            lambda response, item: "A" in response,
            "http://x/v1", "m", "", max_workers=1, request_timeout=5, max_tokens=300,
        )
    assert sent.call_count == 1 and r["failed_requests"] == 1


def test_longbench_fit_shortens_a_document_already_under_the_budget():
    captured = {}

    def fake_run(name, items, build, *args, **kwargs):
        captured["build"] = build
        return {"score": 0.0, "total": 0}

    items = [{"context": "word " * 2000, "question": "q", "answer": "A",
              "choice_A": "a", "choice_B": "b", "choice_C": "c", "choice_D": "d"}]
    with patch.object(oc, "_load_longbench_v2", return_value=items), \
            patch.object(oc, "_get_model_max_len", return_value=None), \
            patch.object(oc, "_run_benchmark", side_effect=fake_run):
        oc._run_longbench_v2("http://x/v1", "m", "", "/data", 1, 5, 0, 300,
                             max_input_tokens=100000)
    build = captured["build"]
    full = build(items[0])[0]["content"]
    half = build(items[0], fit=0.5)[0]["content"]
    assert len(half) < 0.6 * len(full)
