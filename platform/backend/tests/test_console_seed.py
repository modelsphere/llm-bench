"""Exercise seed against only users and keys in an isolated database."""
import secrets

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

import seed
from app.core.auth import generate_api_key
from app.db.models import ApiKey, User, UserRole


@pytest.fixture
def engine(monkeypatch):
    db = create_engine("sqlite://")
    User.__table__.create(db)
    ApiKey.__table__.create(db)
    monkeypatch.setattr(seed, "_session", lambda: Session(db))
    monkeypatch.delenv("BOOTSTRAP_CONSOLE_USERNAME", raising=False)
    monkeypatch.delenv("BOOTSTRAP_CONSOLE_API_KEY", raising=False)
    with Session(db) as session:
        for name in ("reader", "other"):
            session.add(User(username=name, password_hash="unused", email=name+"@example.com",
                             role=UserRole.USER))
        session.commit()
    return db


def test_optional_console_key_is_independent_and_idempotent(engine, monkeypatch):
    seed.ensure_console_key()
    with Session(engine) as session:
        assert session.query(ApiKey).count() == 0
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "reader")
    for _ in range(2):
        token, _, digest = generate_api_key()
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
        seed.ensure_console_key()
        seed.ensure_console_key()
    with Session(engine) as session:
        assert session.query(ApiKey).count() == 2
        key = session.query(ApiKey).filter_by(key_hash=digest).one()
        assert session.get(User, key.user_id).username == "reader"
        assert session.get(User, key.user_id).role == UserRole.USER
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "other")
    with pytest.raises(SystemExit, match="another account"):
        seed.ensure_console_key()
    with pytest.raises(SystemExit, match="different account"):
        seed.ensure_service_account("autotune", token)
    with Session(engine) as session:
        assert session.query(User).count() == 2


def test_bad_key_and_missing_account_fail_closed(engine, monkeypatch):
    for username, token in [("reader", ""), ("reader", "llmb_short"),
                            ("absent", "llmb_" + secrets.token_urlsafe(32))]:
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", username)
        monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
        with pytest.raises(SystemExit):
            seed.ensure_console_key()
    with Session(engine) as session:
        assert session.query(ApiKey).count() == 0
        assert session.query(User).count() == 2


def test_console_fresh_account(engine, monkeypatch):
    token, _, _ = generate_api_key()
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_CREATE_USER", "true")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "pocreader")
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_API_KEY", token)
    for _ in range(2):
        seed.ensure_console_key()
    with Session(engine) as session:
        owner = session.query(User).filter_by(username="pocreader").one()
        assert owner.role == UserRole.USER and session.query(ApiKey).one().user_id == owner.id
    seed.ensure_service_account("autotune", generate_api_key()[0])
    monkeypatch.setenv("BOOTSTRAP_CONSOLE_USERNAME", "autotune")
    with pytest.raises(SystemExit, match="ordinary user"):
        seed.ensure_console_key()
