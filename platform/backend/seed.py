#!/usr/bin/env python3
"""Bring a database to a usable state: schema, first admin, starter benchmarks,
and — optionally — a service account for another platform.

Runs as the chart's migrate Job after every install and upgrade, and by hand
for local development. Every step is idempotent: re-running it changes nothing
that already exists, and never resets a password someone has since changed.

    ADMIN_EMAIL=me@example.com ADMIN_USERNAME=me ADMIN_PASSWORD=... python seed.py

Environment:
    ADMIN_EMAIL, ADMIN_USERNAME, ADMIN_PASSWORD
        Required. There is deliberately no default password: a platform whose
        first admin is `admin / AdminPass123` is a platform anyone can log into.
    BOOTSTRAP_CONSOLE_USERNAME, BOOTSTRAP_CONSOLE_API_KEY
        Optional pair. Register a separate Console key for an existing account.
    BOOTSTRAP_CONSOLE_CREATE_USER
        Set to true to create the missing ordinary user with a random password.
    BOOTSTRAP_CONSOLE_REVOKE_KEY, BOOTSTRAP_SERVICE_REVOKE_KEY
        Optional old keys to retire after the corresponding consumers switch.
    SERVICE_USERNAME, SERVICE_API_KEY
        Optional. Creates an account with the `service` role and gives it this
        exact API key — the value the other platform is configured with (e.g.
        LLM AutoTune's AUTOTUNE_LLMBENCH_API_KEY). The key must start with
        `llmb_`; only its hash is stored. Mint one with scripts/gen-prod-secrets.sh.
"""
from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import yaml  # noqa: E402

from app.core.auth import API_KEY_PREFIX, get_password_hash, hash_api_key  # noqa: E402
from app.core.config import settings  # noqa: E402

SEED_BENCHMARKS = ("perf-suite-v1.yaml", "bench-smoke-v1.yaml", "bench-quick-v1.yaml")
# A seeded key is a secret someone generated for this deployment, not a
# placeholder; refuse anything short enough to have been typed by hand.
MIN_SERVICE_KEY_LENGTH = len(API_KEY_PREFIX) + 32


def _session():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    return sessionmaker(create_engine(settings.DATABASE_URL_SYNC, echo=False))()


def _repo_root() -> Path:
    here = Path(__file__).resolve().parent
    for candidate in (here, *here.parents):
        if (candidate / "benchmarks").is_dir():
            return candidate
    raise FileNotFoundError("no benchmarks/ directory above seed.py")


def run_migrations() -> None:
    from alembic import command
    from alembic.config import Config
    ini = os.path.join(os.path.dirname(os.path.abspath(__file__)), "alembic.ini")
    command.upgrade(Config(ini), "head")
    print("[seed] migrations applied")


def ensure_admin(email: str, username: str, password: str) -> int:
    """The first admin. Matched on email OR username so a re-run never creates
    a second account — and never rewrites the password of the one it finds."""
    from app.db.models import User, UserRole

    session = _session()
    try:
        user = (session.query(User)
                .filter((User.email == email) | (User.username == username)).first())
        if user is not None:
            print(f"[seed] admin {user.username!r} exists — left as it is")
            return user.id
        user = User(email=email, username=username,
                    password_hash=get_password_hash(password), role=UserRole.ADMIN)
        session.add(user)
        session.commit()
        print(f"[seed] created admin {username!r} ({email})")
        return user.id
    finally:
        session.close()


def ensure_seed_benchmark(owner_id: int, filename: str) -> None:
    """Create each starter once. An existing slug belongs to its current owner."""
    from sqlalchemy.orm import selectinload

    from app.api.benchmarks import _compute_config_hash
    from app.db.models import Benchmark, BenchmarkModule, BenchmarkStatus

    root = _repo_root()
    data = yaml.safe_load((root / "benchmarks" / filename).read_text())
    # The frozen catalog identifies references by absolute path. Keep the
    # source YAML portable and resolve bundled paths on the installing host.
    if filename == "bench-quick-v1.yaml":
        for module in data["modules"]:
            params = module["params"]
            for field in ("dataset_path", "dataset_dir"):
                if field in params:
                    params[field] = str(root / params[field])
    session = _session()
    try:
        if session.query(Benchmark).filter_by(slug=data["slug"]).first() is not None:
            print(f"[seed] benchmark {data['slug']!r} exists — left as it is")
            return
        bench = Benchmark(
            slug=data["slug"], name=data["name"], description=data.get("description", ""),
            version=str(data.get("version", "1")),
            status=BenchmarkStatus(data.get("status", "active")),
            created_by_user_id=owner_id,
        )
        session.add(bench)
        session.flush()
        for i, mod in enumerate(data["modules"]):
            session.add(BenchmarkModule(
                benchmark_id=bench.id, module_name=mod["module_name"],
                params_json=mod.get("params", {}),
                metric_configs_json=mod.get("metric_configs", []),
                weight=mod["weight"], order_index=mod.get("order_index", i),
                skip_if_prev_failed=bool(mod.get("skip_if_prev_failed", False)),
            ))
        session.commit()
        # Hash what the database holds (Numeric weights come back as Decimals),
        # so it matches what the API computes for the same benchmark later.
        session.expire_all()
        reloaded = (session.query(Benchmark).options(selectinload(Benchmark.modules))
                    .filter_by(id=bench.id).one())
        reloaded.config_hash = _compute_config_hash(reloaded)
        session.commit()
        print(f"[seed] created benchmark {data['slug']!r}")
    finally:
        session.close()


def _retire_previous(session, user_id, name, current, previous, *, installed):
    """Retire only the specified seed key in the same transaction as its replacement."""
    from app.db.models import ApiKey

    if previous is None:
        return
    if (not previous.startswith(API_KEY_PREFIX) or len(previous) < MIN_SERVICE_KEY_LENGTH
            or previous == current):
        raise SystemExit("[seed] expected a different previous API key")
    old = session.query(ApiKey).filter_by(key_hash=hash_api_key(previous)).one_or_none()
    if old is None and installed:
        # Bench revocation deletes the row. A repeated upgrade has nothing left to do.
        return
    if old is None or old.user_id != user_id or old.name != name:
        raise SystemExit("[seed] previous API key was not seeded for this account")
    session.delete(old)


def ensure_service_account(username: str, api_key: str) -> None:
    """Add a service key. An explicit previous key opts in to scoped rotation."""
    from app.db.models import ApiKey, User, UserRole

    if os.getenv("BOOTSTRAP_SERVICE_REVOKE_KEY") is not None and not re.fullmatch(
        re.escape(API_KEY_PREFIX) + r"[A-Za-z0-9_-]{32,}", api_key
    ):
        raise SystemExit("[seed] invalid replacement service API key format")
    if not api_key.startswith(API_KEY_PREFIX) or len(api_key) < MIN_SERVICE_KEY_LENGTH:
        raise SystemExit(
            f"[seed] SERVICE_API_KEY must start with {API_KEY_PREFIX!r} and be at least "
            f"{MIN_SERVICE_KEY_LENGTH} characters — generate one with scripts/gen-prod-secrets.sh"
        )
    session = _session()
    try:
        user = session.query(User).filter_by(username=username).first()
        if user is None:
            user = User(
                email=f"{username}@service.invalid", username=username,
                # Never logs in with a password; this one exists only because
                # the column is required, and nobody knows it.
                password_hash=get_password_hash(secrets.token_urlsafe(32)),
                role=UserRole.SERVICE,
            )
            session.add(user)
            session.flush()
            print(f"[seed] created service account {username!r}")
        elif user.role != UserRole.SERVICE:
            raise SystemExit(
                f"[seed] {username!r} exists with role {user.role.value!r}; refusing to "
                "turn a person's account into a service account — pick another SERVICE_USERNAME"
            )
        key_hash = hash_api_key(api_key)
        existing = session.query(ApiKey).filter_by(key_hash=key_hash).first()
        if existing is not None and existing.user_id != user.id:
            raise SystemExit("[seed] SERVICE_API_KEY already belongs to a different account")
        _retire_previous(session, user.id, "seeded", api_key,
                         os.getenv("BOOTSTRAP_SERVICE_REVOKE_KEY"), installed=existing is not None)
        if existing is None:
            session.add(ApiKey(user_id=user.id, name="seeded",
                               key_prefix=api_key[:12], key_hash=key_hash))
            print(f"[seed] installed the service API key for {username!r}")
        session.commit()
    finally:
        session.close()


def ensure_console_key() -> None:
    """Register the Console credential independently of AutoTune's service key."""
    from app.db.models import ApiKey, User, UserRole

    username = os.environ.get("BOOTSTRAP_CONSOLE_USERNAME")
    token = os.environ.get("BOOTSTRAP_CONSOLE_API_KEY")
    if username is None and token is None:
        return
    if not username or not token:
        raise SystemExit("[seed] Console bootstrap requires an existing username and a nonempty key")
    if not re.fullmatch(re.escape(API_KEY_PREFIX) + r"[A-Za-z0-9_-]{32,}", token):
        raise SystemExit("[seed] invalid Console API key format")
    with _session() as session:
        owner = session.query(User).filter_by(username=username).one_or_none()
        if os.getenv("BOOTSTRAP_CONSOLE_CREATE_USER") == "true":
            if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{2,63}", username):
                raise SystemExit("[seed] invalid Console username")
            if owner is None:
                email = f"{username}@console.invalid"
                if session.query(User.id).filter_by(email=email).first():
                    raise SystemExit("[seed] Console email already in use")
                owner = User(username=username, email=email, role=UserRole.USER,
                             password_hash=get_password_hash(secrets.token_urlsafe(32)))
                session.add(owner)
                session.flush()
            elif owner.role != UserRole.USER:
                raise SystemExit("[seed] Console provisioning requires an ordinary user")
        if owner is None:
            raise SystemExit("[seed] Console API key owner does not exist")
        key_hash = hash_api_key(token)
        existing = session.query(ApiKey).filter_by(key_hash=key_hash).one_or_none()
        if existing is not None and existing.user_id != owner.id:
            raise SystemExit("[seed] Console API key belongs to another account")
        _retire_previous(session, owner.id, "console-proxy", token,
                         os.getenv("BOOTSTRAP_CONSOLE_REVOKE_KEY"), installed=existing is not None)
        if existing is None:
            session.add(ApiKey(user_id=owner.id, name="console-proxy",
                               key_prefix=token[:12], key_hash=key_hash))
        session.commit()


def main() -> None:
    ap = argparse.ArgumentParser(description="Migrate and seed the LLMBench database")
    ap.add_argument("--admin-email", default=os.environ.get("ADMIN_EMAIL", ""))
    ap.add_argument("--admin-username", default=os.environ.get("ADMIN_USERNAME", ""))
    ap.add_argument("--admin-password", default=os.environ.get("ADMIN_PASSWORD", ""))
    ap.add_argument("--service-username", default=os.environ.get("SERVICE_USERNAME", "autotune"))
    ap.add_argument("--service-api-key", default=os.environ.get("SERVICE_API_KEY", ""))
    ap.add_argument("--skip-migrations", action="store_true")
    args = ap.parse_args()

    missing = [n for n, v in (("ADMIN_EMAIL", args.admin_email),
                              ("ADMIN_USERNAME", args.admin_username),
                              ("ADMIN_PASSWORD", args.admin_password)) if not v]
    if missing:
        raise SystemExit(f"[seed] set {', '.join(missing)} — there is no default admin")

    if not args.skip_migrations:
        run_migrations()
    admin_id = ensure_admin(args.admin_email, args.admin_username, args.admin_password)
    for filename in SEED_BENCHMARKS:
        ensure_seed_benchmark(admin_id, filename)
    if args.service_api_key:
        if args.service_api_key == os.environ.get("BOOTSTRAP_CONSOLE_API_KEY"):
            raise SystemExit("[seed] use separate service and Console API keys")
        ensure_service_account(args.service_username, args.service_api_key)
    ensure_console_key()
    print("[seed] done")


if __name__ == "__main__":
    main()
