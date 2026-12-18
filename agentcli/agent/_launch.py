"""Private capabilities for invocation-scoped stock background launches."""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .tasks import BackgroundTask, TaskManager

logger = logging.getLogger(__name__)


class LaunchScope:
    def __init__(self, manager: TaskManager, owner_id: str) -> None:
        self.manager = manager
        self.owner_id = owner_id
        self.records: list[BackgroundTask] = []
        self.starts: list[tuple[BackgroundTask, asyncio.Task[None]]] = []
        self.settle_seconds = 10.0
        self.closed = False

    def validate(self, manager: TaskManager) -> None:
        if manager is not self.manager or self.closed:
            raise RuntimeError("Invocation launch admission is closed")
        if len(self.records) >= manager.policy.max_retained_tasks:
            raise ValueError("Invocation launch limit reached")

    def admit(self, manager: TaskManager, record: BackgroundTask) -> None:
        self.validate(manager)
        self.records.append(record)

    async def _close_subset(
        self,
        records: list[BackgroundTask],
        starts: list[tuple[BackgroundTask, asyncio.Task[None]]],
    ) -> None:
        await self.manager._cleanup_records(records, self.settle_seconds)

    async def settle_from(self, record_index: int, start_index: int) -> None:
        await self._close_subset(self.records[record_index:], self.starts[start_index:])

    async def close(self) -> None:
        self.closed = True
        await self._close_subset(self.records, self.starts)


invocation_launch: ContextVar[LaunchScope | None] = ContextVar("invocation_launch", default=None)
admitted_launch: ContextVar[LaunchScope | None] = ContextVar("admitted_launch", default=None)
