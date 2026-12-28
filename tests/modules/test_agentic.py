"""Use the real Agentic loader and executor against the suite's local HTTP service."""

import json

import pytest
from bench.modules import get_module


@pytest.mark.integration
@pytest.mark.parametrize("concurrency", [1, 2])
def test_agentic_actual_shards(mock_endpoint, tmp_path, monkeypatch, concurrency):
    from bench.tests.d_agentic import _mq

    for key in (
        "BASE_URL",
        "MESSAGES_URL",
        "CHAT_COMPLETIONS_URL",
        "MODEL_NAME",
        "API_KEY",
    ):
        monkeypatch.setattr(_mq, key, getattr(_mq, key))
    records = [
        {
            "messages": [{"role": "user", "content": "Hello"}],
            "parameters": {"max_tokens": 16},
        }
    ]
    (tmp_path / "conversation.json").write_text(json.dumps(records))
    cls = get_module("agentic")
    params = cls.ParamsSchema(
        dataset_path=str(tmp_path), concurrency=concurrency, max_seconds=1
    )
    result = cls().run(mock_endpoint, params, str(tmp_path))
    assert result.error is None, result.error
    assert result.metrics["window_evidence"]["nonempty_shards"] == 1
    assert result.metrics["total_queries"] > 0
    measured = cls.measurement_provider(params, result)
    if concurrency == 2:
        assert measured is None and "sharding" in result.error
        return
    (point,) = measured.points
    (rate,) = [r for r in point.readings if r.id == "agentic.output_character_rate"]
    assert rate.value == result.metrics["output_cps_mean"] > 0
    assert point.axes == {"concurrency": 1}
