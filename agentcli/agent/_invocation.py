"""Private ownership adapter for execution tasks within one invocation."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from typing import Any, TypeVar, cast

from ._launch import LaunchScope

T = TypeVar("T")

logger = logging.getLogger(__name__)

invocation_lifecycle_override: ContextVar[bool | None] = ContextVar(
    "invocation_lifecycle_override", default=None
)


def invocation_lifecycle_enabled() -> bool:
    """Return whether invocation-scoped lifecycle ownership is active.

    Enabled by default; set ``AGENTCLI_INVOCATION_LIFECYCLE=0`` for instant rollback.
    """
    return os.environ.get("AGENTCLI_INVOCATION_LIFECYCLE", "1").strip() != "0"


class InvocationLifecycle:
    """Keep execution task ownership separate from orchestration decisions."""

    def __init__(self, owner_id: str) -> None:
        self.owner_id = owner_id
        self.tasks: list[asyncio.Task[Any]] = []
        self.launch_scope: LaunchScope | None = None
        self._cancelled = False
        self._stage_timeout: asyncio.Timeout | None = None

    def register(self, task: asyncio.Task[Any]) -> None:
        self.tasks.append(task)

    def unregister(self, task: asyncio.Task[Any]) -> None:
        if task in self.tasks:
            self.tasks.remove(task)

    def check_cancelled(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError

    async def await_value(self, value: Awaitable[T]) -> T:
        """Borrow existing futures while retaining inline coroutine context."""
        if asyncio.isfuture(value):
            return cast(T, await asyncio.shield(value))
        return await value

    def check_completion(self, before: int) -> None:
        consumer = asyncio.current_task()
        if consumer is not None and consumer.cancelling() > before:
            self.cancel()
        self.check_cancelled()

    async def run_stage(self, factory: Callable[[], Awaitable[T]]) -> T:
        self.check_cancelled()
        consumer = asyncio.current_task()
        before = consumer.cancelling() if consumer is not None else 0
        try:
            try:
                async with asyncio.timeout(None) as scope:
                    self._stage_timeout = scope
                    try:
                        result = await factory()
                    finally:
                        self._stage_timeout = None
            except Exception:
                self.check_completion(before)
                raise
            self.check_completion(before)
            return result
        finally:
            self._stage_timeout = None

    def cancel(self) -> None:
        if self._cancelled:
            return
        self._cancelled = True
        if self.launch_scope is not None:
            self.launch_scope.closed = True
        scope = self._stage_timeout
        if scope is not None and not scope.expired():
            scope.reschedule(asyncio.get_running_loop().time())
        for task in list(self.tasks):
            if not task.done() and not task.cancelling():
                task.cancel()

    async def close_launches(self) -> None:
        if not self._cancelled or self.launch_scope is None:
            return
        cleanup = asyncio.create_task(self.launch_scope.close())
        cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                cancelled = True
        await cleanup
        if cancelled:
            raise asyncio.CancelledError

    async def drain(self) -> None:
        for task in list(self.tasks):
            if not task.done():
                if not task.cancelling():
                    task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except BaseException:  # noqa: BLE001 - preserve legacy drain behavior
                    logger.debug("Unexpected error cancelling loop task")
        self.tasks.clear()
