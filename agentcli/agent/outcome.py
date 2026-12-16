"""Shared wording when a loop ends without terminal completion evidence."""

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
