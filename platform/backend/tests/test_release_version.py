"""A deployment can use an arbitrary image tag. Report the running API's version."""

import json
import tomllib
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import admin
from app.main import app


def test_release_versions():
    root = Path(__file__).resolve().parents[3]
    chart = yaml.safe_load((root / "deploy/helm/llm-bench/Chart.yaml").read_text())
    backend = tomllib.loads((root / "platform/backend/pyproject.toml").read_text())
    frontend = json.loads((root / "platform/frontend/package.json").read_text())
    assert app.version == chart["appVersion"] == backend["project"]["version"]
    assert app.version == frontend["version"]
    compose = (root / "docker-compose.yml").read_text()
    for component in ("backend", "frontend"):
        assert f"llm-bench-{component}:${{LLMBENCH_VERSION:-{app.version}}}" in compose


def test_admin_version_is_independent_of_image_tag(monkeypatch, tmp_path):
    api = FastAPI(version=app.version)
    api.include_router(admin.router)
    api.dependency_overrides[admin.require_admin] = lambda: None
    session = AsyncMock()
    session.execute.return_value = Mock(scalar_one_or_none=lambda: "example_revision")
    api.dependency_overrides[admin.get_async_session] = lambda: session
    info = tmp_path / "build_info.json"
    info.write_text(json.dumps({"git_sha": "abc1234", "image_tag": "custom-build"}))
    monkeypatch.setattr(admin, "_BUILD_INFO_PATH", info)
    response = TestClient(api).get("/admin/version")
    assert response.status_code == 200
    payload = response.json()
    assert payload["backend"]["version"] == api.version
    assert payload["backend"]["image_tag"] == "custom-build"
    assert payload["alembic_revision"] == "example_revision"
