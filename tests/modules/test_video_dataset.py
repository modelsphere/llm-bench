import base64
import io
import json
import stat
import zipfile
from pathlib import Path

import pytest
import yaml
from PIL import Image

from bench.examples.video_zips import main
from bench.modules import get_module, video_dataset as dataset
from bench.modules.video_dataset import video_samples
from bench.modules.video_template import request_body


def image(fmt="PNG"):
    data = io.BytesIO()
    Image.new("RGB", (32, 32), "red").save(data, fmt)
    return data.getvalue()


def pack(tmp_path, row, **images):
    path = tmp_path / "data.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        if row is not None:
            text = row if isinstance(row, str) else json.dumps(row)
            archive.writestr("dataset.jsonl", "\n" + text + "\n")
        for key, value in images.items():
            archive.writestr(key, value)
    return path


def test_example_archives_and_mixed_modes(tmp_path):
    main(tmp_path)
    for mode, filename, roles in [
        ("flf2v", "first-last-v1.zip", ["first_frame", "last_frame"]),
        ("r2v", "msr-v1.zip", ["reference_image", "background_image"]),
    ]:
        path = tmp_path / filename
        sample, = video_samples(path, mode)
        assert sample.progress == 1 and sample.line_no == 1
        assert [r for r, _ in sample.images] == roles
        assert sample.images[0][1] not in repr(sample)
        with pytest.raises(ValueError, match="line 1"):
            list(video_samples(path, "r2v" if mode == "flf2v" else "flf2v"))
    assert len(list(tmp_path.iterdir())) == 2


def test_versioned_phanmovie_datasets(tmp_path):
    source = tmp_path / "source"
    assets = source / "assets"
    (assets / "wan2_2_i2v").mkdir(parents=True)
    for name in ("first.jpg", "last.jpg", "reference.jpg"):
        (assets / name).write_bytes(image("JPEG"))
    rows = []
    for name in ("02_wooden_boat.jpg", "03_laptop_coffee.jpg", "07_robot_arm.png", "09_cat_window.jpg"):
        path = assets / "wan2_2_i2v" / name
        path.write_bytes(image("PNG" if name.endswith(".png") else "JPEG"))
        rows.append({"prompt": name, "media": [path.relative_to(source).as_posix()]})
    inputs = {"first_last": {"prompt": "Pan to the sea"}, "image": rows[::-1]}
    (source / "phanmovie.json").write_text(json.dumps({"inputs": inputs}))
    main(tmp_path, source)

    root = Path(__file__).resolve().parents[2]
    for filename in ("phanmovie-v3.yaml", "phanmovie-frames-v1.yaml", "phanmovie-msr-v1.yaml"):
        template = root / "benchmarks" / filename
        spec, = yaml.safe_load(template.read_text())["modules"]
        cls = get_module(spec["module_name"])
        params = cls.ParamsSchema(**spec["params"])
        assert params.dataset_path != cls.ParamsSchema().dataset_path
        path = root / params.dataset_path if params.mode == "t2v" else tmp_path / Path(params.dataset_path).name
        samples = list(video_samples(path, params.mode, max_references=4))
        assert len(samples) == len({s.prompt for s in samples}) == 6
        assert samples[-1].progress == 1
        for sample in samples:
            body = request_body(params.request_template, params.mode, sample, "phan-m1")
            assert body["content"][0] == {"type": "text", "text": sample.prompt}
            assert [b["role"] for b in body["content"][1:]] == [role for role, _ in sample.images]
        if params.mode == "r2v":
            assert [s.prompt for s in samples[1:5]] == [row["prompt"] for row in rows]
            assert [role for role, _ in samples[-1].images] == ["reference_image"] * 2


@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_file_and_inline_bytes_round_trip(tmp_path, fmt):
    raw = image(fmt)
    data = base64.b64encode(raw).decode()
    row = {"first_frame": "images/f", "last_frame": {"base64": data}}
    path = pack(tmp_path, row, **{"images/f": raw})
    sample, = video_samples(path, "flf2v")
    assert sample.prompt == ""
    assert sample.images == [("first_frame", data), ("last_frame", data)]


@pytest.mark.parametrize("row,match", [
    (None, "missing dataset.jsonl"), ("", "empty dataset.jsonl"),
    ("{", "line 2: invalid JSONL"), ("[]", "line 2: expected a JSON"),
    ('{"first_frame":"ok","first_frame":"ok"}', "duplicate JSON"),
    ({"first_frame": "ok"}, "line 2: missing last_frame"),
    ({"first_frame": "ok", "last_frame": "absent"}, "line 2: last_frame: image not found"),
    ({"first_frame": "ok", "last_frame": {"base64": "!!"}}, "line 2: last_frame: invalid Base64"),
    ({"first_frame": "bad", "last_frame": "ok"}, "line 2: first_frame: invalid or oversized"),
    ({"first_frame": "ok", "last_frame": "ok", "reference_images": ["ok"]}, "line 2: expected only"),
])
def test_bad_records(tmp_path, row, match):
    path = pack(tmp_path, row, ok=image(), bad=image("JPEG")[:-20])
    with pytest.raises(ValueError, match=match):
        list(video_samples(path, "flf2v"))


@pytest.mark.parametrize("source", ["https://example.test/a", "file:///a", "/tmp/a", "../a", "a/../b", "a\\b"])
def test_never_follow_paths_outside_the_archive(tmp_path, source):
    path = pack(tmp_path, {"first_frame": source, "last_frame": "ok"})
    with pytest.raises(ValueError, match="line 2: first_frame"):
        list(video_samples(path, "flf2v"))


@pytest.mark.parametrize("kind", ["duplicate", "symlink", "traversal"])
def test_unsafe_archive(tmp_path, kind):
    path = pack(tmp_path, {})
    with zipfile.ZipFile(path, "a") as archive:
        if kind == "duplicate":
            with pytest.warns(UserWarning):
                archive.writestr("dataset.jsonl", "{}")
        elif kind == "symlink":
            link = zipfile.ZipInfo("link")
            link.external_attr = stat.S_IFLNK << 16
            archive.writestr(link, "ok")
        else:
            archive.writestr("../ok", "x")
    with pytest.raises(ValueError, match="unsafe|duplicate"):
        list(video_samples(path, "flf2v"))


@pytest.mark.parametrize("row,match", [
    ({"reference_images": ["ok"]}, "invalid prompt"),
    ({"prompt": "a"}, "missing reference_images"),
    ({"prompt": "a", "reference_images": ["ok"] * 5}, "at most 4"),
    ({"prompt": "a", "reference_images": ["ok", "x"]}, r"reference_images\[1\]"),
    ({"prompt": "a", "background_image": ["ok", "ok"]}, "background_image:"),
    ({"prompt": "a", "reference_images": ["ok"], "last_frame": "ok"}, "expected only"),
])
def test_invalid_msr(tmp_path, row, match):
    with pytest.raises(ValueError, match=f"line 2: .*{match}"):
        list(video_samples(pack(tmp_path, row, ok=image()), "r2v", max_references=4))


def test_size_limits(tmp_path, monkeypatch):
    raw = image()
    path = pack(tmp_path, {"first_frame": "ok", "last_frame": "ok"}, ok=raw)
    monkeypatch.setattr(dataset, "MAX_REQUEST_BYTES", 5)
    with pytest.raises(ValueError, match="line 2: record"):
        list(video_samples(path, "flf2v"))
    monkeypatch.setattr(dataset, "MAX_REQUEST_BYTES", len(raw) * 2)
    with pytest.raises(ValueError, match="last_frame: encoded images"):
        list(video_samples(path, "flf2v"))
    monkeypatch.setattr(dataset, "MAX_IMAGE_BYTES", len(raw) - 1)
    with pytest.raises(ValueError, match="first_frame: image exceeds"):
        list(video_samples(path, "flf2v"))
