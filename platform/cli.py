#!/usr/bin/env python3
"""LLMBench command-line client. Run python platform/cli.py --help.

LLMBENCH_API selects the platform API (default http://localhost:8080/api).
LLMBENCH_TOKEN selects the saved token file (default ~/.llmbench_token).
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import quote


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

API = os.environ.get("LLMBENCH_API", "http://localhost:8080/api").rstrip("/")
TOKEN_FILE = os.environ.get("LLMBENCH_TOKEN", os.path.expanduser("~/.llmbench_token"))


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _req(method: str, path: str, token: str | None = None, body: dict | None = None) -> dict:
    url = f"{API}{path}"
    headers: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        # Validation details can include the entire request, including secrets.
        try:
            detail = json.loads(exc.read()).get("detail")
        except (ValueError, AttributeError):
            detail = None
        if isinstance(detail, list):
            detail = " · ".join(
                item["msg"] for item in detail
                if isinstance(item, dict) and isinstance(item.get("msg"), str)
            )
        message = detail if isinstance(detail, str) and detail else "Request rejected"
        sys.exit(f"Error {exc.code}: {message}")
    except (urllib.error.URLError, TimeoutError):
        sys.exit("Cannot reach LLMBench. Check LLMBENCH_API and the platform service.")
    except ValueError:
        sys.exit("Expected JSON from LLMBench. Check the API base URL in LLMBENCH_API.")


def _get_token() -> str:
    if os.path.exists(TOKEN_FILE):
        with open(TOKEN_FILE) as f:
            token = f.read().strip()
        if token:
            return token
    sys.exit("Not logged in. Run: python platform/cli.py login --email EMAIL")


def _save_token(token: str) -> None:
    with open(TOKEN_FILE, "w") as f:
        f.write(token)
    os.chmod(TOKEN_FILE, 0o600)


def _clear_token() -> None:
    if os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_login(args: argparse.Namespace) -> None:
    email = args.email
    if args.password:
        password = args.password
    else:
        password = getpass.getpass("Password: ")

    resp = _req("POST", "/auth/login", body={"email": email, "password": password})
    token: str = resp["access_token"]
    _save_token(token)
    print(f"Logged in as {email} (role={resp['role']})")
    print(f"Token saved to {TOKEN_FILE}")


def cmd_logout(_args: argparse.Namespace) -> None:
    _clear_token()
    print("Logged out.")


def cmd_whoami(args: argparse.Namespace) -> None:
    token = _get_token()
    resp = _req("GET", "/auth/me", token=token)
    print(f"id={resp['id']}  username={resp['username']}  role={resp['role']}  email={resp['email']}")


def cmd_modules(args: argparse.Namespace) -> None:
    token = _get_token()
    resp = _req("GET", "/modules", token=token)
    for m in resp["modules"]:
        print(f"  {m['name']:<30} {m['display_name']}")


def cmd_benchmarks(args: argparse.Namespace) -> None:
    token = _get_token()
    resp = _req("GET", "/benchmarks", token=token)
    for b in resp["benchmarks"]:
        only = b.get("measurement_only", False)
        mode = "measurement only" if only else "native scoring"
        if only and not b.get("sealed_digest"):
            mode += ", unsealed, cannot submit"
        print(f"  {b['slug']:<30} [{b['status']}, {mode}]  {b['name']}"
              f"  #{b['id']} version={b['version']} config={b.get('config_hash') or '-'}")
        for module in b.get("modules", []):
            weight = "" if only else f" weight={module['weight']}"
            print(f"    - {module['module_name']}{weight}")


def _check_override(modules: list[dict]) -> None:
    # Older descriptors may not declare capabilities. Refuse a silent no-op
    # when all modules explicitly say they ignore the fixed override.
    if modules and all(m.get("supports_concurrency_override") is False for m in modules):
        sys.exit("No selected module supports --concurrency. Use the configured defaults.")


def _benchmark_pins(slug: str, token: str, *, fixed: bool) -> dict:
    # Use the same optimistic checks as the web client. A concurrent edit must
    # surface as a conflict instead of silently submitting to a different version.
    benchmark = _req("GET", f"/benchmarks/{slug}", token=token)
    if (not isinstance(benchmark, dict) or type(benchmark.get("id")) is not int
            or benchmark["id"] <= 0 or benchmark.get("slug") != slug):
        sys.exit("Unexpected benchmark identity. Check the benchmark slug and LLMBENCH_API.")
    if benchmark.get("status") != "active":
        sys.exit("This benchmark is not active. Review the benchmarks list.")
    if benchmark.get("measurement_only") and not benchmark.get("sealed_digest"):
        sys.exit("This measurement-only benchmark is unsealed. Choose a sealed version.")
    if fixed:
        _check_override(benchmark.get("modules", []))
    pins = {
        "expected_benchmark_id": benchmark["id"],
        "expected_measurement_only": benchmark.get("measurement_only", False),
    }
    if benchmark.get("config_hash"):
        pins["expected_benchmark_config_hash"] = benchmark["config_hash"]
    if benchmark.get("sealed_digest"):
        pins["expected_benchmark_digest"] = benchmark["sealed_digest"]
    return pins


def cmd_submit(args: argparse.Namespace) -> None:
    token = _get_token()

    if args.module:
        name = quote(args.module, safe="")
        if args.concurrency is not None:
            _check_override([_req("GET", f"/modules/{name}", token=token)])
        path = f"/submissions/modules/{name}/submit"
        extra = {}
    else:
        slug = quote(args.benchmark, safe="")
        path = f"/submissions/benchmarks/{slug}/submit"
        extra = _benchmark_pins(slug, token, fixed=args.concurrency is not None)

    if args.concurrency is not None:
        extra["concurrency_override"] = args.concurrency
    elif args.bfcl_grid:
        extra["bfcl_concurrency_grid"] = args.bfcl_grid

    payload = {"endpoint_url": args.url, "model": args.model, "api_key": args.api_key}
    if extra:
        payload["extra_params"] = extra

    sub = _req("POST", path, token=token, body=payload)
    if (not isinstance(sub, dict) or type(sub.get("id")) is not int or sub["id"] <= 0
            or not {"status", "endpoint_url", "endpoint_model"}.issubset(sub)):
        sys.exit("Unexpected submission response. Check My Submissions before submitting again.")
    print(f"Submission #{sub['id']} queued.")
    print(f"  Status: {sub['status']}")
    print(f"  Endpoint: {sub['endpoint_url']} / {sub['endpoint_model']}")
    if sub.get("benchmark_id") is not None:
        print(f"  Benchmark: #{sub['benchmark_id']} config={sub.get('benchmark_config_hash') or '-'}")
    if sub.get("measurement_only"):
        print("  Measurement only. Eligibility is evaluated externally.")
    print(f"\nTrack progress: python platform/cli.py tail {sub['id']}")


def cmd_tail(args: argparse.Namespace) -> None:
    token = _get_token()

    last_status = None
    try:
        while True:
            s = _req("GET", f"/submissions/{args.submission_id}", token=token)
            if s.get("id") != args.submission_id:
                sys.exit("Unexpected submission ID. Check LLMBENCH_API.")
            status = s["status"]

            if status != last_status:
                if last_status is not None:
                    print()
                last_status = status

            # Build a compact one-line summary
            parts = [f"[{status.upper()}]"]
            if s.get("measurement_only"):
                parts.append("measurement only")
            else:
                if s.get("score_total") is not None:
                    parts.append(f"score={s['score_total']:.4f}")
                if s.get("passed") is not None:
                    parts.append(f"passed={'✓' if s['passed'] else '✗'}")
                for run in s.get("runs", []):
                    if run["status"] == "done" and run.get("score") is not None:
                        parts.append(f"{run['module_name']}={run['score']:.4f}")
            if s.get("error"):
                parts.append(f"error={s['error'][:60]}")

            print(f"\rSubmission #{s['id']}  {'  '.join(parts)}  ", end="", flush=True)

            if status in ("done", "failed", "canceled"):
                print()  # newline after final state
                break

            time.sleep(3)
    except KeyboardInterrupt:
        print()
        sys.exit(0)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def _nonempty(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("provide a non-empty value")
    return value.strip()


def _positive(value: str) -> int:
    if not value.strip().isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError("expected a positive integer")
    return int(value)


def _grid(value: str) -> list[int]:
    # Parse the command-line syntax. The API validates the effective grid and budget.
    return [_positive(level) for level in value.replace("，", ",").split(",")]


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="python platform/cli.py", description="LLM Benchmark Platform CLI",
        epilog="Set LLMBENCH_API to override http://localhost:8080/api.",
    )
    sub = parser.add_subparsers(required=True)

    # login
    p_login = sub.add_parser("login", help="Login to the platform")
    p_login.add_argument("--email", required=True, help="Email address")
    p_login.add_argument("--password", help="Password (omit to prompt)")
    p_login.set_defaults(func=cmd_login)

    # logout
    p_logout = sub.add_parser("logout", help="Clear stored credentials")
    p_logout.set_defaults(func=cmd_logout)

    # whoami
    p_who = sub.add_parser("whoami", help="Show current user")
    p_who.set_defaults(func=cmd_whoami)

    # modules
    p_mods = sub.add_parser("modules", help="List available test modules")
    p_mods.set_defaults(func=cmd_modules)

    # benchmarks
    p_bench = sub.add_parser("benchmarks", help="List benchmarks")
    p_bench.set_defaults(func=cmd_benchmarks)

    # submit
    p_sub = sub.add_parser("submit", help="Submit an endpoint for benchmarking")
    dest = p_sub.add_mutually_exclusive_group(required=True)
    dest.add_argument("--benchmark", type=_nonempty, metavar="SLUG", help="Benchmark slug")
    dest.add_argument("--module", type=_nonempty, metavar="NAME", help="Single module (ad-hoc)")
    p_sub.add_argument("--url", required=True, type=_nonempty, help="Model API base URL")
    p_sub.add_argument("--model", required=True, type=_nonempty, help="Served model name")
    p_sub.add_argument("--api-key", metavar="KEY", default="", help="Optional model API key")
    concurrency = p_sub.add_mutually_exclusive_group()
    concurrency.add_argument("--concurrency", type=_positive, help="Fixed concurrency override")
    concurrency.add_argument("--bfcl-grid", type=_grid, metavar="1,3,8",
                             help="Increasing levels for a standalone BFCL benchmark")
    p_sub.set_defaults(func=cmd_submit)

    # tail
    p_tail = sub.add_parser("tail", help="Watch a submission's progress")
    p_tail.add_argument("submission_id", type=_positive, metavar="ID", help="Submission ID")
    p_tail.set_defaults(func=cmd_tail)

    args = parser.parse_args()
    if getattr(args, "bfcl_grid", None) and args.module:
        p_sub.error("--bfcl-grid requires --benchmark with a single BFCL module")
    args.func(args)


if __name__ == "__main__":
    main()
