"""Shared wording when a loop ends without terminal completion evidence."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from .events import LoopEvent

UNVERIFIED_COMPLETION = (
    "[loop error] Completion unverified: the agent ended without a final result."
)


@asynccontextmanager
async def closing_loop_stream(
    stream: AsyncIterator[LoopEvent],
) -> AsyncIterator[AsyncIterator[LoopEvent]]:
    """Close a consumer-created loop stream before reporting its outcome."""
    try:
        yield stream
    finally:
        close = getattr(stream, "aclose", None)
        if close is not None:
            await close()


async def close_resource_safely(
    resource: object | None,
    label: str,
    log: logging.Logger,
) -> bool:
    """Close an async resource without masking an active return value or exception."""
    if resource is None:
        return True
    aclose = getattr(resource, "aclose", None)
    if aclose is None:
        return True
    try:
        result = await aclose()
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to close %s during cleanup (%s)", label, type(exc).__name__)
        return False
    return result is not False
