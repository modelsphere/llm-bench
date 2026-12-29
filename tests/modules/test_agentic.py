"""Use the real Agentic loader and executor against the suite's local HTTP service."""

import json

import pytest
from bench.modules import get_module


@pytest.mark.integration
@pytest.mark.parametrize(("count", "concurrency"), [(1, 1), (5, 4), (1, 2)])
def test_agentic_actual_shards(mock_endpoint, tmp_path, count, concurrency):
    records = [
        {
            "messages": [{"role": "user", "content": "Hello"}],
            "parameters": {"max_tokens": 16},
        }
    ]
    (tmp_path / "conversation.json").write_text(json.dumps(records * count))
    cls = get_module("agentic")
    params = cls.ParamsSchema(
        dataset_path=str(tmp_path), concurrency=concurrency, max_seconds=1
    )
    result = cls().run(mock_endpoint, params, str(tmp_path))
    if count < concurrency:
        assert "reduce concurrency" in result.error
        assert cls.measurement_provider(params, result) is None
        return
    assert result.error is None, result.error
    window = result.metrics["window_evidence"]
    assert window["nonempty_shards"] == concurrency
    assert len(window["requests_by_user"]) == concurrency
    assert min(window["requests_by_user"]) > 0
    assert sum(window["requests_by_user"]) == (
        result.metrics["total_queries"] + result.metrics["incomplete_queries"]
    )
    assert result.metrics["total_queries"] > 0
    measured = cls.measurement_provider(params, result)
    (point,) = measured.points
    (rate,) = [r for r in point.readings if r.id == "agentic.output_character_rate"]
    assert rate.value == result.metrics["output_cps_mean"] > 0
    assert point.axes == {"concurrency": concurrency}
