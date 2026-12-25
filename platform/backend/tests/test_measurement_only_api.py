"""Round-trip the definition through JSON, admin YAML, preview, seal and submission."""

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
