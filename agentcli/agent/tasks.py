"""Session-owned bounded background processes with explicit terminal states."""

from __future__ import annotations

import asyncio
import logging
import os
import shlex
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..policy import RunPolicy
from ..processes import ProcessTree, drain, spawn_options, terminate

logger = logging.getLogger(__name__)


@dataclass
class BackgroundTask:
    id: str
    command: str
    cwd: str
    status: str = "running"
    owner_run_id: str | None = None
    start_time: float = field(default_factory=time.time)
    end_time: float | None = None
    returncode: int | None = None
    process: asyncio.subprocess.Process | None = None
    _reader_task: asyncio.Task[Any] | None = None
    tree: ProcessTree | None = None
    buffer: bytearray = field(default_factory=bytearray)
    truncated: bool = False

    @property
    def output_lines(self) -> deque[str]:
        return deque(self.buffer.decode("utf-8", "replace").splitlines())

    @property
    def uptime_seconds(self) -> float:
        return (self.end_time or time.time()) - self.start_time

    def to_summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "command": self.command,
            "status": self.status,
            "returncode": self.returncode,
            "pid": self.process.pid if self.process else None,
            "uptime_seconds": round(self.uptime_seconds, 2),
            "truncated": self.truncated,
        }

    def to_detail(self) -> dict[str, Any]:
        return {
            **self.to_summary(),
            "cwd": self.cwd,
            "start_time": self.start_time,
            "end_time": self.end_time,
            "total_lines": len(self.output_lines),
        }


@dataclass
class _Finalization:
    record: BackgroundTask
    process: asyncio.subprocess.Process | None = None
    tree: ProcessTree | None = None
    cleanup: asyncio.Task[None] | None = None
    tree_close_started: bool = False
    tree_close_failed: bool = False
    acquisition: asyncio.Task[None] | None = None
    late_cleanup: asyncio.Task[None] | None = None
    failed: bool = False
    stop_requested: bool = False


class TaskManager:
    _acquisition_settle_seconds = 10.0

    def __init__(self, root_dir: str | Path | None = None, policy: RunPolicy | None = None) -> None:
        self.policy = policy or RunPolicy(root=Path(root_dir or Path.cwd()))
        self.root_dir = self.policy.root
        self._tasks: dict[str, BackgroundTask] = {}
        self._closed = False
        self._finalizers: dict[int, _Finalization] = {}
        self._pending_late_cleanups: set[asyncio.Task[None]] = set()

    def _can_evict(self, task: BackgroundTask) -> bool:
        if task.status == "running":
            return False
        state = self._finalizers.get(id(task))
        if state is None:
            return True
        if state.acquisition is not None and not state.acquisition.done():
            return False
        if state.late_cleanup is not None and not state.late_cleanup.done():
            return False
        if state.failed or state.tree_close_failed:
            return False
        if task.process is not None and task.process.returncode is None:
            return False
        if task._reader_task is not None and not task._reader_task.done():
            return False
        return state.cleanup is None or (
            state.cleanup.done()
            and not state.cleanup.cancelled()
            and state.cleanup.exception() is None
        )

    async def start_task(self, command: str, cwd: str | Path | None = None) -> BackgroundTask:
        from ._launch import admitted_launch

        scope = admitted_launch.get()
        if scope is not None:
            scope.validate(self)
        work_dir = self.policy.command(command, cwd)
        if self._closed:
            raise RuntimeError("Task manager is closed")
        if sum(t.status == "running" for t in self._tasks.values()) >= self.policy.max_tasks:
            raise ValueError("Active task limit reached")
        while len(self._tasks) >= self.policy.max_retained_tasks:
            completed = next((k for k, t in self._tasks.items() if self._can_evict(t)), None)
            if completed is None:
                raise ValueError("Task retention limit reached")
            removed = self._tasks.pop(completed)
            self._finalizers.pop(id(removed), None)
        from ..runtime import active_run_id

        task = BackgroundTask(
            "task_" + uuid.uuid4().hex, command, str(work_dir), owner_run_id=active_run_id.get()
        )
        if scope is not None:
            scope.admit(self, task)
        self._tasks[task.id] = task
        from ._invocation import invocation_lifecycle_enabled

        if scope is not None or invocation_lifecycle_enabled():
            self._finalizers[id(task)] = _Finalization(task)

        async def acquire() -> None:
            parts = shlex.split(command, posix=os.name != "nt")
            if os.name == "nt":
                parts = [p.strip('"') for p in parts]
            task.process = await asyncio.create_subprocess_exec(
                *parts,
                cwd=str(work_dir),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                stdin=asyncio.subprocess.PIPE,
                **spawn_options(self.policy),
            )
            state = self._finalizers.get(id(task))
            if state is not None:
                state.process = task.process
            task.tree = ProcessTree(task.process.pid)
            if state is not None:
                state.tree = task.tree
            task._reader_task = asyncio.create_task(self._read_stream(task))

        try:
            if scope is not None:
                start = asyncio.create_task(acquire())
                self._finalizers[id(task)].acquisition = start
                scope.starts.append((task, start))
                await asyncio.shield(start)
            else:
                await acquire()
        except asyncio.CancelledError:
            if scope is not None:
                raise
            if task.process:
                await self._stop_process(task)
            task.status = "killed"
            task.end_time = time.time()
            task.returncode = task.process.returncode if task.process else None
            raise
        except Exception as exc:  # noqa: BLE001 — public boundary returns explicit failure
            if task.process:
                await self._stop_process(task)
            task.status = "failed"
            task.end_time = time.time()
            task.returncode = -1
            task.buffer.extend(str(exc).encode("utf-8")[: self.policy.max_output_bytes])
        return task

    def _retain_late_cleanup(self, task: BackgroundTask, start: asyncio.Task[None]) -> None:
        state = self._finalizers.get(id(task))
        if state is None or state.record is not task or state.late_cleanup is not None:
            return

        async def settle() -> None:
            try:
                try:
                    await asyncio.shield(start)
                except (Exception, asyncio.CancelledError):  # noqa: BLE001 - owned start settled
                    logger.debug("Invocation process launch incomplete")
                await self._stop_owned_record(task)
            except Exception:  # noqa: BLE001 - retain resource for manager recovery
                state.failed = True
                logger.debug("Invocation late process cleanup incomplete")

        late_task = asyncio.create_task(settle())
        state.late_cleanup = late_task
        self._pending_late_cleanups.add(late_task)
        late_task.add_done_callback(self._pending_late_cleanups.discard)

    async def _settle_acquisition(self, task: BackgroundTask, state: _Finalization) -> bool:
        start = state.acquisition
        if start is None:
            return True
        try:
            done, _ = await asyncio.wait({start}, timeout=self._acquisition_settle_seconds)
        except asyncio.CancelledError:
            self._retain_late_cleanup(task, start)
            raise
        if not done:
            self._retain_late_cleanup(task, start)
            logger.debug("Invocation process acquisition pending")
            return False
        return True

    async def _stop_owned_record(self, task: BackgroundTask) -> None:
        state = self._finalizers.get(id(task))
        if state is None or state.record is not task:
            return
        if not await self._settle_acquisition(task, state):
            return
        if task.status == "running" and (state.process is None or state.process.returncode is None):
            state.stop_requested = True
        await self._finalize_process(task)
        if state.process is None:
            task.status = "killed" if task.status == "running" else task.status
            if task.end_time is None:
                task.end_time = time.time()
        if task._reader_task is not None:
            if not task._reader_task.done():
                task._reader_task.cancel()
            await asyncio.gather(task._reader_task, return_exceptions=True)
        if state.process is not None and state.process.returncode is not None:
            if state.stop_requested:
                task.status = "killed"
            task.returncode = state.process.returncode
            if task.end_time is None:
                task.end_time = time.time()

    async def _stop_process(self, task: BackgroundTask) -> None:
        if id(task) in self._finalizers:
            await self._finalize_process(task)
        elif task.process is not None:
            await terminate(task.process, task.tree)

    async def _finalize_process(self, task: BackgroundTask) -> None:
        state = self._finalizers.get(id(task))
        if state is None or state.record is not task or state.process is None:
            return
        if state.cleanup is None:
            # Publish the one cleanup owner before any await. Waiter cancellation
            # must not interrupt process/tree shutdown shared with the monitor.
            state.cleanup = asyncio.create_task(self._close_process(state))
        cleanup = state.cleanup
        try:
            await asyncio.shield(cleanup)
            state.failed = False
        except Exception:
            state.failed = True
            if state.cleanup is cleanup:
                state.cleanup = None
            raise

    async def _close_process(self, state: _Finalization) -> None:
        proc = state.process
        if proc is None:
            return
        async with asyncio.timeout(10):
            if not state.tree_close_started:
                state.tree_close_started = True
                if state.tree is not None:
                    try:
                        state.tree._close_checked()
                    except OSError:
                        state.tree_close_failed = True
                        logger.debug("Process tree ownership unconfirmed")
            await terminate(proc, None)
            if proc.stdin:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.stdin.wait_closed(), 5)
                except (OSError, BrokenPipeError):
                    pass

    async def _read_stream(self, task: BackgroundTask) -> None:
        proc = task.process
        if proc is None:
            return
        reader = asyncio.create_task(drain(proc.stdout, task.buffer, self.policy.max_output_bytes))
        try:
            async with asyncio.timeout(self.policy.timeout_seconds):
                await proc.wait()
                if id(task) in self._finalizers:
                    await self._finalize_process(task)
                elif task.tree:
                    task.tree.close()
                task.truncated = await reader
        except TimeoutError:
            task.status = "timed_out"
        except asyncio.CancelledError:
            task.status = "killed"
            raise
        finally:
            if id(task) in self._finalizers:
                try:
                    await self._stop_process(task)
                except Exception:  # noqa: BLE001 - retain record for later recovery
                    logger.debug("Process finalization incomplete")
            else:
                await self._stop_process(task)
            if id(task) not in self._finalizers and proc.stdin:
                proc.stdin.close()
                try:
                    await proc.stdin.wait_closed()
                except (OSError, BrokenPipeError):
                    pass
            if not reader.done():
                reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
            task.end_time = time.time() if proc.returncode is not None else None
            task.returncode = proc.returncode
            if task.status == "running":
                state = self._finalizers.get(id(task))
                task.status = (
                    "killed"
                    if state is not None and state.stop_requested
                    else "completed"
                    if proc.returncode == 0
                    else "failed"
                )

    def list_tasks(self) -> list[dict[str, Any]]:
        return [t.to_summary() for t in self._tasks.values()]

    def get_task(self, task_id: str) -> BackgroundTask | None:
        return self._tasks.get(task_id)

    def get_status(self, task_id: str) -> dict[str, Any]:
        task = self.get_task(task_id)
        return task.to_detail() if task else {"error": "Task not found", "status": "unknown"}

    def get_logs(self, task_id: str, tail: int = 50, offset: int = 0) -> dict[str, Any]:
        task = self.get_task(task_id)
        if not task:
            return {"error": "Task not found", "lines": []}
        lines = list(task.output_lines)
        tail = max(1, min(tail, 1000))
        selected = lines[max(0, offset) : max(0, offset) + tail] if offset > 0 else lines[-tail:]
        return {
            "task_id": task_id,
            "status": task.status,
            "lines": selected,
            "total_lines": len(lines),
            "returncode": task.returncode,
            "truncated": task.truncated,
        }

    async def send_input(self, task_id: str, input_text: str) -> dict[str, Any]:
        self.policy.command("owned stdin")
        task = self.get_task(task_id)
        if not task or not task.process or task.status != "running" or not task.process.stdin:
            return {"success": False, "error": "Task is not running"}
        data = (input_text.rstrip("\n") + "\n").encode("utf-8")
        if len(data) > self.policy.max_output_bytes:
            return {"success": False, "error": "Input exceeds byte limit"}
        try:
            task.process.stdin.write(data)
            await asyncio.wait_for(task.process.stdin.drain(), self.policy.timeout_seconds)
            return {"success": True, "task_id": task_id}
        except (OSError, TimeoutError) as exc:
            return {"success": False, "error": str(exc)}

    async def kill_task(self, task_id: str) -> dict[str, Any]:
        self.policy.command("owned cancellation")
        task = self.get_task(task_id)
        if not task:
            return {"success": False, "error": "Task not found"}
        if id(task) in self._finalizers:
            await self._stop_owned_record(task)
        elif task.status == "running" and task._reader_task:
            task._reader_task.cancel()
            await asyncio.gather(task._reader_task, return_exceptions=True)
            task.status = "killed"
        return {"success": True, "task_id": task_id, "status": task.status}

    async def cleanup_all(self) -> None:
        self._closed = True
        for task in self._tasks.values():
            state = self._finalizers.get(id(task))
            if state is not None and state.acquisition is not None:
                if not await self._settle_acquisition(task, state):
                    continue
                if state.late_cleanup is not None:
                    done, _ = await asyncio.wait(
                        {state.late_cleanup}, timeout=self._acquisition_settle_seconds
                    )
                    if not done:
                        logger.debug("Invocation late process cleanup pending")
                        continue
                    await asyncio.shield(state.late_cleanup)
            if task._reader_task:
                if not task._reader_task.done():
                    task._reader_task.cancel()
                await asyncio.gather(task._reader_task, return_exceptions=True)
            if task.process is not None:
                if id(task) in self._finalizers:
                    try:
                        await self._stop_process(task)
                    except Exception:  # noqa: BLE001 - continue other owned records
                        logger.debug("Process finalization incomplete")
                        continue
                else:
                    await self._stop_process(task)
                if id(task) not in self._finalizers and task.process.stdin:
                    task.process.stdin.close()
                    try:
                        await task.process.stdin.wait_closed()
                    except OSError:
                        pass
                if task.process.stdout:
                    await drain(task.process.stdout, task.buffer, self.policy.max_output_bytes)
                task.returncode = task.process.returncode
                if task.status == "running":
                    task.status = "killed"
                task.end_time = time.time()
