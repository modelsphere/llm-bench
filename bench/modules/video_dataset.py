"""Read one image-conditioned video sample at a time, without extracting a ZIP."""

from __future__ import annotations

import base64
import binascii
import io
import json
import stat
import zipfile
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from PIL import Image

MAX_IMAGE_BYTES = 24 * 1024 * 1024
MAX_REQUEST_BYTES = 32 * 1024 * 1024
MANIFEST = "dataset.jsonl"
Mode = Literal["frames", "msr"]


@dataclass(frozen=True)
class VideoSample:
    line_no: int
    progress: float
    prompt: str
    # Ordered (Phanmovie role, Base64) pairs. Do not log image data.
    images: list[tuple[str, str]] = field(repr=False)


def _safe_path(name: str) -> bool:
    return bool(name) and not any(c in name for c in ("\\", ":", "\x00")) and all(
        part not in ("", ".", "..") for part in name.split("/")
    )


def _unique_keys(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("duplicate JSON field")
    return data


def _image(archive: zipfile.ZipFile, source) -> str:
    if isinstance(source, str):
        if not _safe_path(source):
            raise ValueError("expected an image path inside the ZIP")
        try:
            entry = archive.getinfo(source)
        except KeyError:
            raise ValueError("image not found in ZIP") from None
        if entry.file_size > MAX_IMAGE_BYTES:
            raise ValueError("image exceeds 24 MiB")
        try:
            raw = archive.read(entry)
        except (zipfile.BadZipFile, zlib.error, NotImplementedError, OSError, EOFError):
            raise ValueError("cannot read image from ZIP") from None
    elif isinstance(source, dict) and source.keys() == {"base64"} and isinstance(source["base64"], str):
        try:
            raw = base64.b64decode(source["base64"], validate=True)
        except (ValueError, binascii.Error):
            raise ValueError("invalid Base64") from None
    else:
        raise ValueError("expected a relative image path or an object with a base64 string")
    if len(raw) > MAX_IMAGE_BYTES:
        raise ValueError("image exceeds 24 MiB")
    try:
        # Restrict decoders to self-contained image formats. Verify the container
        # and load pixels as well: truncated JPEGs can pass verify() alone.
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            if image.width * image.height > Image.MAX_IMAGE_PIXELS:
                raise ValueError("image too large")
            image.verify()
        with Image.open(io.BytesIO(raw), formats=("PNG", "JPEG", "WEBP")) as image:
            image.load()
    except (OSError, SyntaxError, EOFError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning):
        raise ValueError("invalid or oversized image (expected PNG, JPEG or WebP)") from None
    return base64.b64encode(raw).decode("ascii")


def _sources(row: dict, mode: Mode):
    if mode == "frames":
        if row.keys() - {"prompt", "first_frame", "last_frame"}:
            raise ValueError("expected only prompt, first_frame and last_frame")
        for role in ("first_frame", "last_frame"):
            if role not in row:
                raise ValueError(f"missing {role}")
            yield role, role, row[role]
    elif mode == "msr":
        if row.keys() - {"prompt", "reference_images", "background_image"}:
            raise ValueError("expected only prompt, reference_images and background_image")
        refs = row.get("reference_images", [])
        if not isinstance(refs, list) or len(refs) > 4:
            raise ValueError("reference_images must be a list of at most 4 images")
        if not refs and "background_image" not in row:
            raise ValueError("missing reference_images or background_image")
        for i, source in enumerate(refs):
            yield f"reference_images[{i}]", "reference_image", source
        if "background_image" in row:
            yield "background_image", "background_image", row["background_image"]
    else:
        raise ValueError("unknown video dataset mode")


def _parse(archive: zipfile.ZipFile, line: bytes, mode: Mode, line_no: int, progress: float) -> VideoSample:
    try:
        row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique_keys)
    except (UnicodeError, json.JSONDecodeError, RecursionError):
        raise ValueError("invalid JSONL record") from None
    if not isinstance(row, dict):
        raise TypeError("expected a JSON object")
    prompt = row.get("prompt", "")
    if not isinstance(prompt, str) or (mode == "msr" and not prompt.strip()):
        raise ValueError("invalid prompt")
    images = []
    for key, role, source in _sources(row, mode):
        try:
            encoded = _image(archive, source)
        except ValueError as exc:
            raise ValueError(f"{key}: {exc}") from None
        images.append((role, encoded))
        if sum(len(data) for _, data in images) > MAX_REQUEST_BYTES:
            raise ValueError(f"{key}: encoded images exceed 32 MiB")
    return VideoSample(line_no, progress, prompt.strip(), images)


def video_samples(path: Path, mode: Mode) -> Iterator[VideoSample]:
    """Paths resolve only against members of this archive, never the host filesystem."""
    with zipfile.ZipFile(path) as archive:
        seen = set()
        for item in archive.infolist():
            name = item.filename.removesuffix("/")
            if name in seen:
                raise ValueError("duplicate ZIP entry")
            seen.add(name)
            if not _safe_path(name) or stat.S_ISLNK(item.external_attr >> 16) or item.flag_bits & 1:
                raise ValueError("unsafe or encrypted ZIP entry")
        if MANIFEST not in archive.namelist():
            raise ValueError(f"missing {MANIFEST} at ZIP root")
        manifest = archive.getinfo(MANIFEST)
        found = False
        with archive.open(manifest) as rows:
            # Bound one line even for highly compressed input; report byte progress
            # so a large inline-image manifest needs only one pass.
            for line_no, line in enumerate(iter(lambda: rows.readline(MAX_REQUEST_BYTES + 1), b""), 1):
                if len(line) > MAX_REQUEST_BYTES:
                    raise ValueError(f"{MANIFEST} line {line_no}: record exceeds 32 MiB")
                if not line.strip():
                    continue
                try:
                    sample = _parse(archive, line, mode, line_no, rows.tell() / manifest.file_size)
                except (ValueError, TypeError) as exc:
                    raise ValueError(f"{MANIFEST} line {line_no}: {exc}") from None
                found = True
                yield sample
        if not found:
            raise ValueError(f"empty {MANIFEST}")
