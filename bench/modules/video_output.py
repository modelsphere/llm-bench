"""Measure delivered pixels from trusted, local copies of completed MP4s."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
from contextlib import closing
from pathlib import Path
from threading import Event
from time import monotonic

import httpx

from bench.modules.base import BenchmarkCancelled

logger = logging.getLogger(__name__)

MAX_VIDEO_BYTES = 512 * 1024 * 1024
DOWNLOAD_SECONDS = 60
PROBE_SECONDS = 120


def trusted_filename(url: str, base_url: str) -> str | None:
    """Never let a submitted endpoint select an arbitrary worker fetch target."""
    base = base_url.rstrip("/") + "/"
    if not base.startswith(("http://", "https://")) or not url.startswith(base):
        return None
    name = url[len(base):]
    return name if re.fullmatch(r"[A-Za-z0-9_-]{1,240}\.mp4", name) else None


def _check_cancel(cancel: Event) -> None:
    if cancel.is_set():
        raise BenchmarkCancelled()


def _download(transport: httpx.BaseTransport, url: str, path: Path, cancel: Event) -> None:
    # A single transport request avoids redirects, cookies, endpoint credentials
    # and the httpx.Client INFO log containing the private result URL.
    request = httpx.Request("GET", url, headers={"Accept-Encoding": "identity"},
                            extensions={"timeout": httpx.Timeout(10).as_dict()})
    deadline = monotonic() + DOWNLOAD_SECONDS
    with closing(transport.handle_request(request)) as response:
        mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
        if (response.status_code != 200 or mime not in ("video/mp4", "application/octet-stream")
                or response.headers.get("content-encoding", "identity").lower() != "identity"):
            raise ValueError("MP4 unavailable")
        length = response.headers.get("content-length")
        if length is not None and not 0 < int(length) <= MAX_VIDEO_BYTES:
            raise ValueError("invalid MP4 size")
        size = 0
        with path.open("wb") as output:
            for chunk in response.iter_bytes():
                _check_cancel(cancel)
                if monotonic() >= deadline:
                    raise TimeoutError("MP4 download timed out")
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise ValueError("MP4 exceeds size limit")
                output.write(chunk)
        if not size or (length is not None and int(length) != size):
            raise ValueError("incomplete MP4")


def _probe_stream(path: Path, cancel: Event, deadline: float, *, decode: bool) -> dict:
    # Force the MP4 demuxer and a local input. V:0 excludes cover art.
    command = [
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
        "-threads", "1", "-select_streams", "V:0", "-count_frames" if decode else "-count_packets",
        "-show_entries", "stream=width,height,nb_frames,nb_read_frames,nb_read_packets", "-of", "json", str(path),
    ]
    _check_cancel(cancel)
    with subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env={"PATH": os.environ.get("PATH", os.defpath)}) as process:
        try:
            while True:
                _check_cancel(cancel)
                if monotonic() >= deadline:
                    raise TimeoutError("MP4 probe timed out")
                try:
                    stdout, _ = process.communicate(timeout=0.5)
                    break
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
    if process.returncode:
        raise ValueError("unreadable MP4")
    # ffprobe may exit successfully despite logging a corrupt stream. In that
    # case the merged output isn't a valid JSON document and coverage is lost.
    stream, = json.loads(stdout)["streams"]
    return stream


def _probe_pixels(path: Path, cancel: Event) -> int:
    deadline = monotonic() + PROBE_SECONDS
    stream = _probe_stream(path, cancel, deadline, decode=False)
    declared = stream.get("nb_frames")
    # A packet count alone isn't a frame count. Use it to check the regular
    # MP4 sample table and fall back to decoding for fragmented/ambiguous files.
    if declared not in (None, "N/A", "0") and declared == stream.get("nb_read_packets"):
        frames = int(declared)
    else:
        stream = _probe_stream(path, cancel, deadline, decode=True)
        frames = int(stream["nb_read_frames"])
    width, height = int(stream["width"]), int(stream["height"])
    if min(width, height, frames) <= 0:
        raise ValueError("invalid MP4 frame count or dimensions")
    return width * height * frames


def output_pixels(urls: list[str], cancel: Event, base: str | None = None) -> int | None:
    """Require full coverage. A failed download never changes task success."""
    if base is None:
        base = os.environ.get("VIDEO_DOWNLOAD_BASE_URL", "")
    if not all(trusted_filename(url, base) for url in urls):
        logger.warning("Video pixel count unavailable: output outside configured download directory")
        return None
    total = 0
    try:
        with httpx.HTTPTransport(trust_env=False) as transport:
            for url in urls:
                _check_cancel(cancel)
                with tempfile.TemporaryDirectory() as directory:
                    path = Path(directory) / "output.mp4"
                    _download(transport, url, path, cancel)
                    _check_cancel(cancel)
                    total += _probe_pixels(path, cancel)
    except (OSError, httpx.HTTPError, httpx.InvalidURL, ValueError, KeyError, TypeError,
            subprocess.SubprocessError) as exc:
        logger.warning("Video pixel count unavailable (%s)", type(exc).__name__)
        return None
    return total
