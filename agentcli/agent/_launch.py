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
        if not records and not starts:
            return
        pending: set[int] = set()
        deadline = asyncio.get_running_loop().time() + self.settle_seconds
        for record, start in starts:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, _ = await asyncio.wait({start}, timeout=remaining)
            if not done:
                pending.add(id(record))
                self.manager._retain_late_cleanup(record, start)
                logger.debug("Invocation process acquisition pending")
                continue
            try:
                await start
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - owned start settled
                logger.debug("Invocation process launch incomplete")
        for record in records:
            if id(record) in pending:
                continue
            try:
                await self.manager._stop_owned_record(record)
            except Exception:  # noqa: BLE001 - retain record and continue owned cleanup
                logger.debug("Invocation process cleanup incomplete")

    async def settle_from(self, record_index: int, start_index: int) -> None:
        await self._close_subset(self.records[record_index:], self.starts[start_index:])

    async def close(self) -> None:
        self.closed = True
        await self._close_subset(self.records, self.starts)


invocation_launch: ContextVar[LaunchScope | None] = ContextVar("invocation_launch", default=None)
admitted_launch: ContextVar[LaunchScope | None] = ContextVar("admitted_launch", default=None)
