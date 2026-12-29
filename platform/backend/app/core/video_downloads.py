"""Serve private video results from an operator-configured internal directory."""
from __future__ import annotations

import re

import httpx
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from app.core.config import settings


def proxy_filename(url: str) -> str | None:
    # A submission endpoint is user-supplied. Never let it choose a backend fetch target.
    base = settings.VIDEO_DOWNLOAD_BASE_URL.rstrip("/") + "/"
    if not base.startswith(("http://", "https://")) or not url.startswith(base):
        return None
    name = url[len(base):]
    return name if re.fullmatch(r"[A-Za-z0-9_-]{1,240}\.mp4", name) else None


async def stream_video(url: str) -> StreamingResponse:
    name = proxy_filename(url)
    if not name:
        raise HTTPException(404, "Video download not available")

    client = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=60)
    try:
        request = client.build_request("GET", url, headers={"Accept-Encoding": "identity"})
        upstream = await client.send(request, stream=True)
        if upstream.status_code in (404, 410):
            raise HTTPException(404, "Video expired or unavailable")
        mime = upstream.headers.get("content-type", "").partition(";")[0].lower()
        if upstream.status_code != 200 or mime not in ("video/mp4", "application/octet-stream"):
            raise HTTPException(502, "Video download failed")
    except BaseException as exc:
        await client.aclose()
        if isinstance(exc, httpx.HTTPError):
            raise HTTPException(502, "Video download failed") from None
        raise

    async def chunks():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    headers = {
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }
    length = upstream.headers.get("content-length", "")
    if length.isdigit() and "content-encoding" not in upstream.headers:
        headers["Content-Length"] = length
    return StreamingResponse(chunks(), media_type="video/mp4", headers=headers)
