import json
from importlib.util import find_spec
import tempfile
import unittest
from pathlib import Path
from bench.bfcl.runner import read_generation_events, score_results
from bench.bfcl.smoke import check_generated_cases
from bench.bfcl.telemetry import aggregate_metrics, EventWriter
from bench.bfcl.trace import TraceWriter


class RunnerTests(unittest.TestCase):
    def test_only_recorded_request_failures_may_have_inference_error_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            category = "multi_turn_base"
            expected = {category: [f"{category}_0", f"{category}_1"]}
            first, second = expected[category]
            path = root / f"BFCL_v4_{category}_result.json"
            path.write_text(
                json.dumps({"id": first, "traceback": "request failed"}) + "\n"
                + json.dumps({"id": second, "result": []}) + "\n"
            )
            check_generated_cases(root, expected, request_failed_cases={first})
            with self.assertRaisesRegex(ValueError, "inference failed"):
                check_generated_cases(root, expected, request_failed_cases={second})
            with self.assertRaisesRegex(ValueError, "unexpected case outcome"):
                check_generated_cases(root, expected, request_failed_cases={first, second})

    def test_case_telemetry_distinguishes_a_recovered_retry_from_a_failed_case(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {"multi_turn_long_context": ["recovered", "interrupted"]}
            attempts = [
                {"case_id": "recovered", "request_index": 0, "status": "error"},
                {"case_id": "recovered", "request_index": 0, "status": "success"},
                {"case_id": "interrupted", "request_index": 0, "status": "success"},
                {"case_id": "interrupted", "request_index": 1, "status": "error"},
            ]
            timing = [
                {"case_id": "recovered", "request_count": 1, "status": "generated"},
                {"case_id": "interrupted", "request_count": 2, "status": "request_failed"},
            ]
            (root / "request_events.jsonl").write_text("\n".join(map(json.dumps, attempts)))
            timing_path = root / "case_events.jsonl"
            timing_path.write_text("\n".join(map(json.dumps, timing)))
            _, _, failures = read_generation_events(root, cases, allow_request_failures=True)
            self.assertEqual(failures, {"interrupted"})
            with self.assertRaisesRegex(ValueError, "unsuccessful model calls"):
                read_generation_events(root, cases, allow_request_failures=False)

            timing[1]["status"] = "inference_error"
            timing_path.write_text("\n".join(map(json.dumps, timing)))
            with self.assertRaisesRegex(ValueError, "disagrees with case outcomes"):
                read_generation_events(root, cases, allow_request_failures=True)

    def test_slo_metrics_measure_generation_http_attempts(self):
        metrics = aggregate_metrics([
            {"status": "success", "ttft_seconds": 0.2, "latency_seconds": 2,
             "completion_tokens": 40},
            {"status": "success", "ttft_seconds": 0.4, "latency_seconds": 1,
             "completion_tokens": 10},
            {"status": "error", "latency_seconds": 2},
            {"phase": "probe", "status": "success", "ttft_seconds": 9,
             "latency_seconds": 9, "completion_tokens": 900},
        ], wall_seconds=10)
        self.assertEqual(metrics["uptime"], 2 / 3)
        self.assertAlmostEqual(metrics["ttft_mean_ms"], 300)
        self.assertEqual(metrics["request_output_tps"], 15)

    def test_slo_rate_requires_usable_telemetry_for_every_success(self):
        complete = {"status": "success", "latency_seconds": 1, "completion_tokens": 10}
        for incomplete in (
            {"status": "success", "latency_seconds": 1},
            {"status": "success", "latency_seconds": 0, "completion_tokens": 10},
        ):
            with self.subTest(event=incomplete):
                self.assertIsNone(aggregate_metrics([complete, incomplete])["request_output_tps"])
        self.assertIsNone(aggregate_metrics([])["uptime"])

    def test_tpm_uses_generation_wall_time_and_excludes_probe(self):
        events = [
            {"status": "success", "prompt_tokens": 100, "completion_tokens": 10},
            {"status": "success", "prompt_tokens": 200, "completion_tokens": 20},
            {"phase": "probe", "status": "success", "prompt_tokens": 999,
             "completion_tokens": 999},
        ]
        metrics = aggregate_metrics(events, wall_seconds=30)
        self.assertEqual(metrics["input_tpm"], 600)
        self.assertEqual(metrics["output_tpm"], 60)
        self.assertEqual(metrics["total_tpm"], 660)

    def test_tpm_partial_usage_does_not_produce_complete_total(self):
        metrics = aggregate_metrics(
            [
                {"status": "success", "prompt_tokens": 100, "completion_tokens": None},
                {"status": "success", "prompt_tokens": 200, "completion_tokens": 20},
            ],
            wall_seconds=30,
        )
        self.assertEqual(metrics["input_tpm"], 600)
        self.assertEqual(metrics["output_tpm"], 40)
        self.assertEqual(metrics["output_usage_coverage"], 0.5)
        self.assertIsNone(metrics["total_tpm"])

    def test_tpm_distinguishes_measured_zero_from_missing_data(self):
        zero = [{"status": "success", "prompt_tokens": 0, "completion_tokens": 0}]
        for key in ("input_tpm", "output_tpm", "total_tpm"):
            self.assertEqual(aggregate_metrics(zero, 30)[key], 0)
            for events, duration in (([], 30), (zero, None), (zero, 0),
                                     ([{"status": "success"}], 30)):
                with self.subTest(key=key, events=events, duration=duration):
                    self.assertIsNone(aggregate_metrics(events, duration)[key])

    def test_score_failure_rows_define_case_results_with_exact_header(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            score = root / "BFCL_v4_simple_python_score.json"
            score.write_text(
                json.dumps({"total_count": 2, "correct_count": 1, "accuracy": 0.5})
                + "\n"
                + json.dumps({"id": "simple_python_1", "valid": False})
                + "\n"
            )
            rows = score_results(
                root, {"simple_python": ["simple_python_0", "simple_python_1"]}
            )
            self.assertEqual([r["success"] for r in rows], [True, False])
            with self.assertRaises(ValueError):
                score_results(root, {"simple_python": ["simple_python_0"]})
            score.write_text(
                json.dumps({"total_count": 2, "correct_count": 1, "accuracy": 0.5})
                + "\n"
                + json.dumps({"id": "alien", "valid": False})
                + "\n"
            )
            with self.assertRaises(ValueError):
                score_results(
                    root, {"simple_python": ["simple_python_0", "simple_python_1"]}
                )

    def test_aggregation_missing_usage_is_not_zero(self):
        metrics = aggregate_metrics(
            [
                {
                    "status": "success",
                    "latency_seconds": 2,
                    "ttft_seconds": 1,
                    "prompt_tokens": 5,
                    "completion_tokens": 2,
                    "cached_input_tokens": None,
                },
                {
                    "status": "error",
                    "latency_seconds": 4,
                    "ttft_seconds": None,
                    "prompt_tokens": None,
                    "completion_tokens": None,
                    "cached_input_tokens": None,
                },
            ]
        )
        self.assertEqual(metrics["request_count"], 2)
        self.assertEqual(metrics["request_error_count"], 1)
        self.assertIsNone(metrics["prompt_tokens_total"])
        self.assertEqual(metrics["usage_coverage"], 0.5)

    def test_trace_strips_credentials_and_has_hash_sidecar(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            writer = TraceWriter(root, "protocol")
            writer.write(
                {
                    "model": "m",
                    "messages": [{"role": "user", "content": "hello"}],
                    "api_key": "secret",
                    "extra_headers": {"Authorization": "secret"},
                },
                {"case_id": "a", "request_index": 0},
            )
            from bench.replay_test.log_replay_tool import load_extract_jsonl

            record = next(load_extract_jsonl(str(root / "trace.jsonl")))
            body = json.loads(record.request_body)
            self.assertNotIn("api_key", body)
            self.assertNotIn("extra_headers", body)
            meta = json.loads((root / "trace-index.jsonl").read_text())
            self.assertEqual(meta["protocol_hash"], "protocol")
            self.assertEqual(len(meta["body_sha256"]), 64)

    def test_event_writer_keeps_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "request_events.jsonl"
            writer = EventWriter(path)
            writer.write({"case_id": "a", "request_index": 0})
            writer.write({"case_id": "a", "request_index": 1})
            self.assertEqual(len(path.read_text().splitlines()), 2)

    def test_trace_preserves_tool_arguments_named_token(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            TraceWriter(root, "p").write(
                {
                    "tools": [
                        {
                            "function": {
                                "parameters": {
                                    "properties": {"token": {"type": "string"}}
                                }
                            }
                        }
                    ]
                },
                {},
            )
            self.assertIn("token", (root / "trace.jsonl").read_text())

    def test_metric_coverage_aliases(self):
        metrics = aggregate_metrics(
            [
                {
                    "status": "success",
                    "ttft_seconds": 1,
                    "latency_seconds": 2,
                    "prompt_tokens": 4,
                    "completion_tokens": None,
                    "cached_input_tokens": 0,
                }
            ]
        )
        self.assertEqual(metrics["ttft_coverage"], 1)
        self.assertEqual(metrics["input_usage_coverage"], 1)
        self.assertEqual(metrics["output_usage_coverage"], 0)
        self.assertEqual(metrics["cache_usage_coverage"], 1)

    @unittest.skipUnless(
        find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK"
    )
    def test_official_inference_boundary_links_multiple_requests(self):
        import httpx
        from openai import OpenAI
        from bench.bfcl.runner import handler_class, write_probe_report

        class Base:
            def inference(self, entry, include_input_log, exclude_state_log):
                return [
                    self.generate_with_backoff(model="served", messages=[])[0]
                    for _ in range(2)
                ]

        def serve(request):
            body = json.loads(request.content)
            self.assertTrue(body["stream"])
            self.assertEqual(body["stream_options"], {"include_usage": True})
            chunks = [
                {
                    "id": "x",
                    "created": 0,
                    "model": "served",
                    "object": "chat.completion.chunk",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                }
            ]
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content="".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                + "data: [DONE]\n\n",
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            Handler = handler_class(
                Base,
                {"manifest": {}, "endpoint": "http://localhost:99/v1", "timeout": 3},
                root,
                phase="probe",
            )
            handler = Handler()
            options = handler._build_client_kwargs()
            self.assertEqual(options["max_retries"], 0)
            self.assertEqual(options["timeout"], 3)
            options["http_client"].close()
            handler.client = OpenAI(
                api_key="unused",
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(serve)),
            )
            responses = handler.inference({"id": "a"}, False, False)
            self.assertEqual(responses[0].choices[0].message.content, "ok")
            events = [
                json.loads(line)
                for line in (root / "request_events.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                [(e["case_id"], e["request_index"]) for e in events],
                [("a", 0), ("a", 1)],
            )
            self.assertTrue(all(e["prompt_tokens"] is None for e in events))
            write_probe_report(root, "a")
            report = json.loads((root / "probe.json").read_text())
            self.assertEqual(report["successful_requests"], 2)
            self.assertFalse(report["tool_call_observed"])
            self.assertFalse(report["tool_result_roundtrip_observed"])
            self.assertFalse(report["stream_usage_observed"])
            handler.client.close()

    @unittest.skipUnless(
        find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK"
    )
    def test_rate_limit_has_one_attempt_and_sanitized_error(self):
        import httpx
        from openai import OpenAI
        from bench.bfcl.runner import handler_class

        count = []

        class Base:
            def inference(self, entry, *args):
                return self.generate_with_backoff(model="served", messages=[])

        def serve(request):
            count.append(1)
            return httpx.Response(
                429,
                json={
                    "error": {
                        "message": "secret http://sensitive.host",
                        "type": "rate_limit",
                    }
                },
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            handler = handler_class(
                Base,
                {"manifest": {}, "endpoint": "http://localhost/v1", "timeout": 3},
                root,
            )()
            handler.client = OpenAI(
                api_key="secret",
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(serve)),
            )
            with self.assertRaisesRegex(
                RuntimeError, "^BFCL request failed: RateLimitError$"
            ):
                handler.inference({"id": "a"}, False, False)
            self.assertEqual(len(count), 1)
            event = json.loads((root / "request_events.jsonl").read_text())
            self.assertEqual(event["http_status"], 429)
            self.assertNotIn("secret", json.dumps(event))
            self.assertNotIn("http://", json.dumps(event))
            handler.client.close()

    @unittest.skipUnless(
        find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK"
    )
    def test_retry_reuses_case_and_request_index(self):
        import httpx
        from openai import OpenAI
        from unittest.mock import patch
        from bench.bfcl.runner import handler_class

        attempts = []

        class Base:
            def inference(self, entry, *args):
                return self.generate_with_backoff(model="served", messages=[])

        chunk = {
            "id": "x",
            "created": 0,
            "model": "served",
            "object": "chat.completion.chunk",
            "choices": [
                {"index": 0, "delta": {"content": "ok"}, "finish_reason": "stop"}
            ],
        }

        def serve(request):
            attempts.append(request)
            if len(attempts) == 1:
                return httpx.Response(503, json={"error": {"message": "busy"}})
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n",
            )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = {
                "manifest": {},
                "endpoint": "http://localhost/v1",
                "timeout": 3,
                "request_retries": 1,
            }
            handler = handler_class(Base, config, root)()
            with OpenAI(
                api_key="unused",
                max_retries=0,
                http_client=httpx.Client(transport=httpx.MockTransport(serve)),
            ) as client:
                handler.client = client
                with patch("bench.bfcl.runner.time.sleep"):
                    handler.inference({"id": "retry"}, False, False)
            events = [
                json.loads(line)
                for line in (root / "request_events.jsonl").read_text().splitlines()
            ]
            self.assertEqual(
                [
                    (e["request_index"], e["http_attempt"], e["http_status"])
                    for e in events
                ],
                [(0, 1, 503), (0, 2, 200)],
            )
            self.assertEqual(aggregate_metrics(events)["infra_error_count"], 0)


class TokenCapAndFailureSeparationTests(unittest.TestCase):
    def test_sampling_overrides_on_the_request_body(self):
        from bench.bfcl.runner import apply_sampling

        body = {"temperature": 0.001, "messages": []}
        self.assertEqual(
            apply_sampling(dict(body), {"max_tokens": 65536}),
            {"temperature": 0.001, "messages": [], "max_tokens": 65536},
        )
        self.assertEqual(apply_sampling(dict(body), {"temperature": 1.0})["temperature"], 1.0)
        self.assertNotIn("temperature", apply_sampling(dict(body), {"temperature": "model"}))
        self.assertEqual(apply_sampling(dict(body), {"top_p": 0.95})["top_p"], 0.95)
        self.assertNotIn("top_p", apply_sampling(dict(body), {}))
        self.assertNotIn(
            "max_completion_tokens",
            apply_sampling({"max_completion_tokens": 10}, {"max_tokens": 20}),
        )

    def test_capped_cases_need_agreeing_request_and_case_events(self):
        from bench.bfcl.runner import read_capped_cases

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            cases = {"irrelevance": ["irrelevance_0", "irrelevance_1"]}
            requests = [
                {"case_id": "irrelevance_0", "request_index": 0, "status": "success", "capped": True},
                {"case_id": "irrelevance_1", "request_index": 0, "status": "success"},
                {"case_id": "irrelevance_1", "request_index": 0, "phase": "probe",
                 "status": "success", "capped": True},
            ]
            outcomes = [
                {"case_id": "irrelevance_0", "status": "reply_capped", "request_count": 1},
                {"case_id": "irrelevance_1", "status": "generated", "request_count": 1},
            ]
            (root / "request_events.jsonl").write_text("\n".join(map(json.dumps, requests)))
            (root / "case_events.jsonl").write_text("\n".join(map(json.dumps, outcomes)))
            self.assertEqual(read_capped_cases(root, cases), {"irrelevance_0"})
            # A capped reply is a successful request: it is not an infra failure.
            _, _, failed = read_generation_events(root, cases, allow_request_failures=False)
            self.assertEqual(failed, set())

            outcomes[0]["status"] = "generated"
            (root / "case_events.jsonl").write_text("\n".join(map(json.dumps, outcomes)))
            with self.assertRaisesRegex(ValueError, "model-failure telemetry"):
                read_capped_cases(root, cases)

    def test_capped_case_error_rows_are_expected_not_inference_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = {"irrelevance": ["irrelevance_0", "irrelevance_1"]}
            (root / "BFCL_v4_irrelevance_result.json").write_text(
                json.dumps({"id": "irrelevance_0", "result": "Error during inference: capped",
                            "traceback": "ReplyCapped"}) + "\n"
                + json.dumps({"id": "irrelevance_1", "result": []}) + "\n"
            )
            check_generated_cases(root, expected, request_failed_cases={"irrelevance_0"})
            with self.assertRaisesRegex(ValueError, "inference failed"):
                check_generated_cases(root, expected, request_failed_cases=set())


def _sse(chunks):
    return "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"


def _chunk(delta, finish=None):
    return {
        "id": "x", "created": 0, "model": "served", "object": "chat.completion.chunk",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


SGLANG_OVERFLOW = (
    "Requested token count exceeds the model's maximum context length of 1000 tokens. "
    "You requested a total of 1200 tokens: {prompt} tokens from the input messages and "
    "{output} tokens for the completion. Please reduce the number of tokens in the input "
    "messages or the completion to fit within the limit."
)


class ContextAndDeadlineTests(unittest.TestCase):
    """v4: what a context overflow, a slow reply and a stalled stream count as."""

    def test_overflow_text_from_sglang_and_vllm(self):
        from bench.context_limit import parse_context_overflow

        self.assertEqual(
            parse_context_overflow(SGLANG_OVERFLOW.format(prompt=968, output=232)), (1000, 968)
        )
        self.assertEqual(
            parse_context_overflow(
                "This model's maximum context length is 32768 tokens. However, you requested "
                "40000 tokens (35000 in the messages, 5000 in the completion)."
            ),
            (32768, 35000),
        )
        self.assertIsNone(parse_context_overflow("Bad request: unknown field"))
        self.assertIsNone(parse_context_overflow("maximum context length is 10 tokens"))

    def test_first_token_counts_reasoning_and_ttft_waits_for_the_answer(self):
        from bench.bfcl.streaming import assemble_stream

        times = iter([1.0, 2.0, 5.0, 6.0, 6.0, 6.0])
        chunks = [
            _chunk({"role": "assistant", "content": ""}),
            _chunk({"reasoning_content": "thinking"}),
            _chunk({"content": "answer"}),
            _chunk({}, "stop"),
        ]
        _, metrics = assemble_stream(chunks, started=0.0, clock=lambda: next(times))
        self.assertEqual(metrics["first_token_seconds"], 2.0)
        self.assertEqual(metrics["ttft_seconds"], 5.0)

    def _run(self, serve, *, config=None, case_id="multi_turn_long_context_0"):
        import httpx
        from openai import OpenAI

        from bench.bfcl.runner import handler_class

        class Base:
            def inference(self, entry, *args):
                return self.generate_with_backoff(model="served", messages=[])

        directory = tempfile.mkdtemp()
        root = Path(directory)
        handler = handler_class(
            Base,
            {"manifest": {}, "endpoint": "http://localhost/v1", "timeout": 3,
             "max_tokens": 500, **(config or {})},
            root,
        )()
        client = OpenAI(
            api_key="unused", max_retries=0,
            http_client=httpx.Client(transport=httpx.MockTransport(serve)),
        )
        handler.client = client
        error = None
        try:
            handler.inference({"id": case_id}, False, False)
        except Exception as exc:  # noqa: BLE001 - the case's outcome is what is under test
            error = exc
        finally:
            client.close()
        def rows(name):
            return [json.loads(line) for line in (root / name).read_text().splitlines()]

        return error, rows("request_events.jsonl"), rows("case_events.jsonl"), root

    @unittest.skipUnless(find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK")
    def test_overflow_is_sent_again_with_the_room_left(self):
        import httpx

        bodies = []

        def serve(request):
            body = json.loads(request.content)
            bodies.append(body)
            if len(bodies) == 1:
                return httpx.Response(400, json={"object": "error", "message": SGLANG_OVERFLOW.format(
                    prompt=968, output=body["max_tokens"])})
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_sse([_chunk({"content": "ok"}, "stop")]),
            )

        error, requests, cases, _ = self._run(serve)
        self.assertIsNone(error)
        self.assertEqual([b["max_tokens"] for b in bodies], [500, 32])
        self.assertEqual([r["status"] for r in requests], ["error", "success"])
        self.assertEqual(requests[0]["refit_max_tokens"], 32)
        self.assertEqual(cases[0]["status"], "generated")

    @unittest.skipUnless(find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK")
    def test_a_conversation_longer_than_the_window_is_a_model_failure(self):
        import httpx

        from bench.bfcl.runner import (
            ContextExceeded,
            read_generation_events,
            read_model_failures,
        )

        def serve(request):
            return httpx.Response(400, json={"object": "error", "message": SGLANG_OVERFLOW.format(
                prompt=1100, output=500)})

        error, requests, cases, root = self._run(serve)
        self.assertIsInstance(error, ContextExceeded)
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0]["model_failure"], "context_exceeded")
        self.assertEqual(cases[0]["status"], "context_exceeded")
        ids = {"multi_turn_long_context": ["multi_turn_long_context_0"]}
        _, _, failed = read_generation_events(root, ids, allow_request_failures=True)
        self.assertEqual(failed, set())
        self.assertEqual(
            read_model_failures(root, ids)["context_exceeded"], {"multi_turn_long_context_0"}
        )

    @unittest.skipUnless(find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK")
    def test_a_reply_streaming_past_the_deadline_is_too_slow_not_infra(self):
        from unittest.mock import patch

        import httpx

        from bench.bfcl.runner import ReplyTimedOut, read_generation_events

        def serve(request):
            return httpx.Response(
                200, headers={"content-type": "text/event-stream"},
                content=_sse([_chunk({"reasoning_content": "x"})] * 3 + [_chunk({}, "stop")]),
            )

        clock = iter(range(0, 1000, 2))
        with patch("bench.bfcl.runner.time.monotonic", lambda: next(clock)), \
                patch("bench.bfcl.streaming.time.monotonic", lambda: next(clock)):
            error, requests, cases, root = self._run(serve, config={"timeout": 3})
        self.assertIsInstance(error, ReplyTimedOut)
        self.assertEqual(requests[-1]["model_failure"], "timed_out")
        self.assertEqual(cases[0]["status"], "reply_timed_out")
        ids = {"multi_turn_long_context": ["multi_turn_long_context_0"]}
        _, _, failed = read_generation_events(root, ids, allow_request_failures=True)
        self.assertEqual(failed, set())

    @unittest.skipUnless(find_spec("openai") and find_spec("httpx"), "requires the isolated BFCL SDK")
    def test_a_stalled_stream_is_an_infrastructure_failure(self):
        import httpx

        from bench.bfcl.runner import RequestFailed

        seen = []

        def serve(request):
            seen.append(request.extensions["timeout"])
            raise httpx.ReadTimeout("no data", request=request)

        error, requests, cases, _ = self._run(serve, config={"timeout": 3600, "idle_timeout": 5})
        self.assertIsInstance(error, RequestFailed)
        self.assertEqual(cases[0]["status"], "request_failed")
        self.assertEqual(requests[0]["status"], "error")
        # The stall limit, not the whole-reply deadline, bounds each read.
        self.assertEqual(seen[0]["read"], 5)
