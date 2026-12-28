"""Serialize mutations and new references to files on the shared frozen volume."""

import asyncio
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_frozen(session: AsyncSession, name: str) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                          {"key": f"frozen:{name}"})


async def check_frozen_paths(session: AsyncSession, params) -> None:
    """Do not attach a new benchmark or direct run to a file being retired."""
    from bench.replay_test import dataset_feed

    paths = set()
    for data in params:
        if not data or data.get("dataset_source") not in (None, "", "fixed"):
            continue
        value = data.get("dataset_path")
        if not isinstance(value, str) or not value:
            continue
        path = Path(value)
        if path.is_absolute() and path.parent == dataset_feed.frozen_root(None):
            paths.add(path)

    for path in sorted(paths):
        name = path.name.removesuffix(".gz").removesuffix(".jsonl")
        # An edit may already hold the benchmark lock. A releaser takes the
        # locks in the opposite order, so defer this edit instead of waiting.
        locked = await session.scalar(
            text("SELECT pg_try_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"frozen:{name}"},
        )
        if not locked:
            raise HTTPException(409, f"Frozen sample {name!r} is changing, retry this request")
        current = await asyncio.to_thread(dataset_feed.resolve_frozen, None, name)
        if current is None or Path(current.path) != path:
            raise HTTPException(409, f"Frozen sample {name!r} is unavailable")
