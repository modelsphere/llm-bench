"""Credential validation failures must not return the submitted body."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient

from app.api import auth
from app.db.models import UserRole
from app.main import request_validation_error


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(auth.router)
    app.add_exception_handler(RequestValidationError, request_validation_error)
    app.dependency_overrides[auth.get_async_session] = lambda: None
    app.dependency_overrides[auth.get_current_user] = lambda: SimpleNamespace(
        role=UserRole.SUPER_ADMIN
    )
    return TestClient(app)


@pytest.mark.parametrize(
    ("path", "body", "field", "kind"),
    [
        (
            "register",
            {
                "email": "hidden@example.invalid",
                "username": "abc",
                "password": "hidden-password",
            },
            "email",
            "value_error",
        ),
        ("login", {"password": "hidden-password"}, "email", "missing"),
        (
            "forgot-password",
            {"email": "hidden@example.invalid"},
            "email",
            "value_error",
        ),
        ("reset-password", {"token": "hidden-token"}, "new_password", "missing"),
        (
            "change-password",
            {"current_password": "hidden-current", "new_password": "hidden"},
            "new_password",
            "string_too_short",
        ),
        ("api-keys", {"name": "hidden" * 20}, "name", "string_too_long"),
    ],
)
def test_auth_validation_preserves_field_and_type_only(client, path, body, field, kind):
    response = client.post(f"/auth/{path}", json=body)
    assert response.status_code == 422
    assert "hidden" not in response.text
    [error] = response.json()["detail"]
    assert set(error) == {"loc", "type", "msg"}
    assert error["loc"] == ["body", field]
    assert error["type"] == kind
    assert error["msg"]


def test_invalid_json_and_wrong_types_do_not_echo_secrets(client):
    for response in (
        client.post(
            "/auth/login",
            content='{"password":"hidden",',
            headers={"Content-Type": "application/json"},
        ),
        client.post("/auth/register", json=["hidden"]),
        client.post(
            "/auth/login", json={"email": "hidden", "password": {"hidden": True}}
        ),
    ):
        assert response.status_code == 422
        assert "hidden" not in response.text
        assert all(set(e) == {"loc", "type", "msg"} for e in response.json()["detail"])


def test_explicit_http_errors_keep_their_messages(client):
    response = client.patch("/auth/admin/users/1/role", json={"role": "super_admin"})
    assert response.status_code == 422
    assert response.json()["detail"] == "super_admin cannot be granted via the API"
