"""Synthetic GPQA protocol fixtures. No dataset or inference service required."""

import csv

import pytest

from bench.modules import get_module
from bench.modules.base import EndpointConfig
from bench.tests.functional import opencompass as oc

TASK = "gpqa_diamond"
COLUMNS = ("Question", "Correct Answer", "Incorrect Answer 1",
           "Incorrect Answer 2", "Incorrect Answer 3")
ROW = ("ROW_1", "VAL_OK", "VAL_X", "VAL_Y", "VAL_Z")


def _csv(root, rows, *, header=COLUMNS, bom=False):
    folder = root / "gpqa"
    folder.mkdir()
    path = folder / "gpqa_diamond.csv"
    with path.open("w", newline="", encoding="utf-8-sig" if bom else "utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(header)
        writer.writerows(rows)


@pytest.mark.parametrize("header,bad", [
    (COLUMNS[:-1], ROW[:-1]),
    (COLUMNS + ("Question",), ROW + ("OTHER",)),
    (COLUMNS, (" ", *ROW[1:])),
    (COLUMNS, (ROW[0], "", *ROW[2:])),
    (COLUMNS, (*ROW[:-1], "")),
    (COLUMNS, (*ROW[:-1], " VAL_OK ")),
    (COLUMNS, ROW[:-1]),
    (COLUMNS, (*ROW, "EXTRA")),
])
def test_bad_gpqa_input_cannot_reduce_the_denominator(tmp_path, monkeypatch, header, bad):
    _csv(tmp_path, [ROW, bad], header=header)
    calls = []

    def unexpected(*args, **kwargs):
        calls.append(1)
        raise AssertionError("invalid GPQA input reached inference")

    monkeypatch.setattr(oc, "_chat_complete", unexpected)
    cls = get_module("opencompass")
    params = cls.ParamsSchema(dataset_dir=str(tmp_path), selected_benchmarks=[TASK],
                              avg_k_gpqa=1, pass_k_gpqa=1)
    result = cls().run(EndpointConfig("https://example.invalid", "fixture"), params,
                       str(tmp_path))
    assert calls == []
    assert TASK not in result.metrics["scores"]
    error = result.metrics["details"][TASK]["error"]
    assert "GPQA" in error and "VAL_OK" not in error
    (point,) = cls.measurement_provider(params, result).points
    quality = [r for r in point.readings if r.id == "opencompass.avg_at_k"]
    assert len(quality) == 1 and quality[0].value is None
    assert quality[0].reason == "collection_failed"


def test_gpqa_accepts_bom_metadata_and_honors_cap(tmp_path):
    _csv(tmp_path, [(*ROW, "extra"), ("",) * 6], header=(*COLUMNS, "Other"), bom=True)
    rows = oc._load_gpqa_diamond(str(tmp_path), 1)
    assert len(rows) == 1 and rows[0]["Question"] == "ROW_1"


@pytest.mark.parametrize("response", ["Answer: ALABEL", "Answer: A2", "Answer: A_"])
def test_gpqa_requires_a_letter_not_a_prefix(response):
    assert not oc._eval_gpqa(response, "A")


@pytest.mark.parametrize("response", ["Answer: A", "Answer: $A$", "answer: a.", "A"])
def test_gpqa_still_accepts_single_choices(response):
    assert oc._eval_gpqa(response, "A")
