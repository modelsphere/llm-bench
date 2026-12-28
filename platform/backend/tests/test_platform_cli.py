"""Drive the documented CLI without an external API or credentials."""

from __future__ import annotations

import io
import json
import runpy
import sys
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from app.api import benchmarks, modules, submissions
from app.schemas.benchmarks import SubmissionCreate

CLI = Path(__file__).resolve().parents[2] / "cli.py"
SUBMIT = [
    "submit",
    "--url",
    "http://fixture/v1",
    "--model",
    " org/test ",
    "--api-key",
    "private",
]
BENCH = {
    "id": 21,
    "slug": "fixture",
    "name": "Fixture",
    "version": "v2",
    "status": "active",
    "measurement_only": True,
    "config_hash": "abcd",
    "sealed_digest": "d" * 64,
}
QUEUED = {
    "id": 54,
    "endpoint_url": "http://fixture/v1",
    "endpoint_model": "org/test",
    "status": "queued",
}


@pytest.fixture
def cli(tmp_path, monkeypatch):
    token = tmp_path / "token"
    token.write_text("local-token")
    monkeypatch.setenv("LLMBENCH_TOKEN", str(token))
    monkeypatch.delenv("LLMBENCH_API", raising=False)
    calls = []

    def run(args, *replies, base="http://localhost:8080/api"):
        monkeypatch.setattr(sys, "argv", [str(CLI), *args])
        responses = iter(replies)

        def send(req, timeout):
            assert req.full_url.startswith(base + "/")
            assert req.get_header("Authorization") == "Bearer local-token"
            assert not urlsplit(req.full_url).query
            path = req.full_url[len(base) :]
            # Resolve against the actual API routers so changing a route without
            # updating the client breaks this test.
            routes = (
                benchmarks.router.routes
                + submissions.router.routes
                + modules.router.routes
            )
            assert any(
                req.method in r.methods and r.path_regex.fullmatch(path) for r in routes
            ), path
            body = json.loads(req.data) if req.data else None
            if req.method == "POST":
                SubmissionCreate.model_validate(body)
            calls.append((req.method, path, body))
            result = next(responses)
            if isinstance(result, Exception):
                raise result
            return io.BytesIO(json.dumps(result).encode())

        monkeypatch.setattr(urllib.request, "urlopen", send)
        runpy.run_path(str(CLI), run_name="__main__")
        return calls

    return run


def test_benchmark_submit_pins_reviewed_configuration_and_grid(cli, capsys):
    calls = cli(
        [*SUBMIT, "--benchmark", "fixture", "--bfcl-grid", "1, 3, 8"],
        BENCH,
        {**QUEUED, "measurement_only": True, "benchmark_id": BENCH["id"]},
    )
    assert calls[0] == ("GET", "/benchmarks/fixture", None)
    method, path, body = calls[1]
    assert (method, path) == ("POST", "/submissions/benchmarks/fixture/submit")
    assert body == {
        "model": "org/test",
        "endpoint_url": "http://fixture/v1",
        "api_key": "private",
        "extra_params": {
            "expected_benchmark_id": 21,
            "expected_measurement_only": True,
            "expected_benchmark_digest": "d" * 64,
            "expected_benchmark_config_hash": "abcd",
            "bfcl_concurrency_grid": [1, 3, 8],
        },
    }
    printed = capsys.readouterr().out
    assert "tail 54" in printed and "Measurement only" in printed
    assert "private" not in printed and "local-token" not in printed


@pytest.mark.parametrize(
    "base",
    ["http://localhost:8090", "http://localhost:8001", "http://localhost:5173/api"],
)
def test_explicit_base_and_ad_hoc_module(cli, monkeypatch, base):
    monkeypatch.setenv("LLMBENCH_API", base + "/")
    [descriptor, (method, path, body)] = cli(
        [*SUBMIT, "--module", "bfcl_v4", "--concurrency", "4"],
        {"supports_concurrency_override": True},
        QUEUED,
        base=base,
    )
    assert descriptor == ("GET", "/modules/bfcl_v4", None)
    assert (method, path) == ("POST", "/submissions/modules/bfcl_v4/submit")
    assert body["extra_params"] == {"concurrency_override": 4}


def test_old_native_benchmark_without_a_digest_is_still_accepted(cli):
    legacy = {
        k: v
        for k, v in BENCH.items()
        if k not in {"measurement_only", "sealed_digest", "config_hash"}
    }
    calls = cli([*SUBMIT, "--benchmark", "fixture"], legacy, QUEUED)
    assert calls[-1][2]["extra_params"] == {
        "expected_benchmark_id": 21,
        "expected_measurement_only": False,
    }


@pytest.mark.parametrize(
    "patch",
    [{"id": -1}, {"slug": "other"}, {"status": "archived"}, {"sealed_digest": None}],
)
def test_reject_unavailable_or_inconsistent_definition_before_post(cli, patch):
    with pytest.raises(SystemExit, match="benchmark"):
        cli([*SUBMIT, "--benchmark", "fixture"], {**BENCH, **patch})


@pytest.mark.parametrize(
    "args",
    [
        [*SUBMIT, "--benchmark", "b", "--module", "m"],
        [*SUBMIT, "--module", "bfcl_v4", "--bfcl-grid", "1,3"],
        [*SUBMIT, "--benchmark", "b", "--bfcl-grid", "1,3", "--concurrency", "1"],
        [*SUBMIT, "--module", "m", "--model", " "],
        ["tail", "0"],
    ],
)
def test_reject_ambiguous_input_before_network(cli, args):
    with pytest.raises(SystemExit) as exc:
        cli(args)
    assert exc.value.code == 2


def test_tail_displays_execution_only_for_measurement_mode(cli, capsys):
    calls = cli(
        ["tail", "54"],
        {
            "id": 54,
            "status": "done",
            "measurement_only": True,
            "score_total": 0,
            "passed": False,
        },
    )
    assert calls == [("GET", "/submissions/54", None)]
    output = capsys.readouterr().out
    assert (
        "measurement only" in output
        and "passed" not in output
        and "score" not in output
    )


def test_conflict_stops_without_retry(cli):
    error = urllib.error.HTTPError(
        "fixture", 409, "conflict", {}, io.BytesIO(b'{"detail":"Benchmark changed"}')
    )
    with pytest.raises(SystemExit, match="409: Benchmark changed"):
        cli([*SUBMIT, "--benchmark", "fixture"], BENCH, error)


def test_validation_failure_excludes_request_body(cli):
    content = b'{"detail":[{"msg":"Check model","input":{"api_key":"private"}}]}'
    error = urllib.error.HTTPError("fixture", 422, "invalid", {}, io.BytesIO(content))
    with pytest.raises(SystemExit, match="^Error 422: Check model$"):
        cli([*SUBMIT, "--module", "bfcl_v4"], error)


def test_missing_submission_identity_does_not_trigger_retry(cli):
    with pytest.raises(SystemExit, match="Check My Submissions"):
        cli([*SUBMIT, "--module", "bfcl_v4"], {"status": "queued"})


def test_wrong_submission_id_in_tail_is_rejected(cli):
    with pytest.raises(SystemExit, match="Unexpected submission ID"):
        cli(["tail", "54"], {"id": 55, "status": "done"})


@pytest.mark.parametrize("target", ["--module", "--benchmark"])
def test_reject_ineffective_fixed_override_before_queueing(cli, target):
    descriptor = {"supports_concurrency_override": False}
    response = (
        descriptor if target == "--module" else {**BENCH, "modules": [descriptor]}
    )
    with pytest.raises(SystemExit, match="supports --concurrency"):
        cli([*SUBMIT, target, "fixture", "--concurrency", "2"], response)
