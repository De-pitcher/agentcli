"""Private ownership adapter for execution tasks within one invocation."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)


class InvocationLifecycle:
    """Keep execution task ownership separate from orchestration decisions."""

    def __init__(self, owner_id: str) -> None:
        self.owner_id = owner_id
        self.tasks: list[asyncio.Task[Any]] = []

    def register(self, task: asyncio.Task[Any]) -> None:
        self.tasks.append(task)

    def unregister(self, task: asyncio.Task[Any]) -> None:
        if task in self.tasks:
            self.tasks.remove(task)

    def cancel(self) -> None:
        for task in list(self.tasks):
            if not task.done():
                task.cancel()

    async def drain(self) -> None:
        for task in list(self.tasks):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except BaseException:  # noqa: BLE001 - preserve legacy drain behavior
                    logger.debug("Unexpected error cancelling loop task")
        self.tasks.clear()
