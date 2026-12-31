"""Round-trip the definition through JSON, admin YAML, preview, seal and submission."""

from pathlib import Path
from uuid import uuid4

import pytest
import yaml
from fastapi.testclient import TestClient

from app.main import app
from app.queue import jobs
from test_benchmark_group_tags_api import _auth_header, _mk_user, _services_available


@pytest.mark.skipif(not _services_available(), reason="requires test PostgreSQL")
def test_preview_create_export_import_and_seal(monkeypatch):
    from unittest.mock import AsyncMock
    from app.api import submissions
    from app.db.models import (
        _async_engine,
        get_sync_session,
        Submission,
        SubmissionStatus,
    )

    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
    monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock())
    monkeypatch.setattr(jobs, "enqueue_submission", lambda *args: None)
    with TestClient(app) as client:
        client.headers.update(_auth_header(_mk_user()))
        base = "/benchmarks/admin/benchmarks"
        slug = "measure-" + uuid4().hex[:10]
        mod = dict(module_name="bfcl_v4", order_index=0, params_json={})
        config = dict(measurement_only=True, modules=[mod])
        data = dict(**config, slug=slug, name="Observations", status="active")
        preview = client.post(base + "/metric-preview", json=config)
        assert preview.status_code == 200, preview.text
        assert preview.json()["measurement_only"] is True
        assert (
            client.post(base, json={**data, "measurement_only": False}).status_code
            == 422
        )
        for conflict in [
            dict(weight=1),
            dict(skip_if_prev_failed=True),
            dict(metric_configs=[dict(role="redline")]),
        ]:
            res = client.post(base, json={**data, "modules": [{**mod, **conflict}]})
            assert res.status_code == 422, res.text
        res = client.post(base, json=data)
        assert res.status_code == 201, res.text
        bench = res.json()
        assert bench["measurement_only"] and bench["modules"][0]["metric_configs"] == []
        url = base + "/" + str(bench["id"])
        assert client.put(url, json={"measurement_only": False}).status_code == 409
        assert (
            client.put(url, json={"modules": [{**mod, "weight": 1}]}).status_code == 422
        )
        exported = yaml.safe_load(client.get(url + "/export").text)
        assert exported["measurement_only"] is True
        exported["slug"] += "-copy"

        def upload():
            return client.post(
                base + "/import",
                files={"file": ("managed.yaml", yaml.safe_dump(exported))},
            )

        exported["modules"][0]["weight"] = 1
        assert upload().status_code == 422
        exported["modules"][0]["weight"] = 0
        imported = upload()
        assert imported.status_code == 201, imported.text
        assert imported.json()["measurement_only"] is True
        submit = "/submissions/benchmarks/" + slug + "/submit"
        body = {"endpoint_url": "http://localhost/v1", "model": "sample"}
        assert client.post(submit, json=body).status_code == 409
        params = dict(
            expected_config_hash=bench["config_hash"],
            expected_preview_digest=preview.json()["preview_digest"],
        )
        res = client.put(url + "/seal", params=params)
        assert res.status_code == 200, res.text
        assert res.json()["measurement_only"] and res.json()["sealed_digest"]
        body["extra_params"] = {"expected_measurement_only": False}
        assert client.post(submit, json=body).status_code == 409
        body["extra_params"] = {"expected_measurement_only": True}
        res = client.post(submit, json=body)
        assert res.status_code == 202, res.text
        accepted = res.json()
        assert accepted["extra_params"]["expected_measurement_only"] is True
        assert accepted["measurement_only"] is True and accepted["measurement_digest"]
        detail = client.get("/submissions/" + str(accepted["id"])).json()
        assert (
            detail["measurement_manifest"]["measurement_only"]
            and detail["measurement_only"]
        )
        assert detail["runs"][0]["metric_configs_json"] == []
        assert "native_report" not in detail["runs"][0]
        with get_sync_session() as session:
            sub = session.get(Submission, accepted["id"])
            sub.status = SubmissionStatus.DONE
            session.commit()
        board = client.get("/leaderboard/" + slug)
        assert board.status_code == 200 and board.json()["rows"] == []
        client.portal.call(_async_engine.dispose)


@pytest.mark.skipif(not _services_available(), reason="requires test PostgreSQL")
def test_video_templates_round_trip_and_seal(monkeypatch):
    from unittest.mock import AsyncMock

    from app.api import submissions
    from app.core.execution import submitted_modules
    from app.db.models import Submission, SubmissionRun, TestModule, _async_engine, get_sync_session
    from app.schemas.benchmarks import VideoPreflightParams

    monkeypatch.setattr(submissions, "_reject_if_cordoned", AsyncMock())
    monkeypatch.setattr(submissions, "_enforce_submission_quota", AsyncMock())
    monkeypatch.setattr(jobs, "enqueue_submission", lambda *args: None)
    examples = Path(__file__).resolve().parents[3] / "benchmarks"
    with TestClient(app) as client:
        client.headers.update(_auth_header(_mk_user()))
        old = "old-video-" + uuid4().hex[:10]
        with get_sync_session() as session:
            session.add(TestModule(name=old, display_name="Retired", description="", default_params_json={},
                                   params_schema_json={"properties": {"video_url_field": {}}}))
            session.commit()
        modules = {m["name"]: m for m in client.get("/modules").json()["modules"]}
        assert old not in modules and client.get("/modules/" + old).status_code == 404
        body = {"endpoint_url": "https://example.test", "model": "custom-model"}
        assert client.post(f"/submissions/modules/{old}/submit", json=body).status_code == 404
        base = "/benchmarks/admin/benchmarks"
        seen = set()
        for filename in ("video-smoke-v1", "phanmovie-v3", "phanmovie-frames-v1", "phanmovie-msr-v1"):
            data = yaml.safe_load((examples / f"{filename}.yaml").read_text())
            data["slug"] += "-" + uuid4().hex[:8]
            mod, = data["modules"]
            name = mod["module_name"]
            seen.add(name)
            descriptor = modules[name]
            assert descriptor["default_params"]["health_path"] == "/health"
            assert descriptor["params_schema"]["properties"]["request_template"]["x-json-editor"]
            imported = client.post(base + "/import", files={"file": ("test.yaml", yaml.safe_dump(data))})
            assert imported.status_code == 201, imported.text
            b = imported.json()
            assert b["modules"][0]["params_json"] == mod["params"]
            url = f"{base}/{b['id']}"
            assert yaml.safe_load(client.get(url + "/export").text)["modules"][0]["params"] == mod["params"]
            preview = client.post(base + "/metric-preview", json={"measurement_only": True, "modules": b["modules"]})
            assert preview.status_code == 200, preview.text
            catalog = preview.json()["metric_catalog"]
            assert {d["id"]: d["unit"] for d in catalog["definitions"]} == {
                "e2e_latency": "ms", "success_rate": "ratio", "video.output_pixel_rate": "MPix/s",
            }
            assert catalog["instances"][0]["capabilities"][0]["statistics"] == ["mean"]
            sealed = client.put(url + "/seal", params={"expected_config_hash": b["config_hash"],
                                                       "expected_preview_digest": preview.json()["preview_digest"]})
            assert sealed.status_code == 200, sealed.text
            assert client.put(url, json={"status": "active"}).status_code == 200
            submitted = client.post(f"/submissions/benchmarks/{data['slug']}/submit", json=body)
            assert submitted.status_code == 202, submitted.text
            with get_sync_session() as session:
                record = session.get(Submission, submitted.json()["id"])
                assert record.endpoint_model == body["model"]
                run = session.get(SubmissionRun, record.execution_snapshot_json["modules"][0]["run_id"])
                frozen, = submitted_modules(record, [run])
                assert frozen.params_json["request_template"] == mod["params"]["request_template"]
                if filename == "video-smoke-v1":
                    # Retired preview runners must not be required for historical downloads.
                    video = "https://cdn.test/old.mp4"
                    download = f"/submissions/{record.id}/runs/{run.id}/videos/0"
                    run.module_name = old
                    run.point_context_json = {"video_urls": [video]}
                    session.commit()
                    stream = AsyncMock(return_value={"ok": True})
                    monkeypatch.setattr(submissions, "stream_video", stream)
                    assert client.get(download).status_code == 200
                    stream.assert_awaited_once_with(video)
        assert seen == VideoPreflightParams.MODULES
        client.portal.call(_async_engine.dispose)
