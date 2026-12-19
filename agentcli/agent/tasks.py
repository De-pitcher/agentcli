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
from typing import Any, Literal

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
    tree_attach_failed: bool = False
    cleanup_status: Literal["pending", "verified", "root_only", "unconfirmed"] = "pending"
    acquisition: asyncio.Task[None] | None = None
    late_cleanup: asyncio.Task[None] | None = None
    failed: bool = False
    stop_requested: bool = False
    stop_task: asyncio.Task[None] | None = None


class TaskManager:
    _acquisition_settle_seconds = 10.0

    def __init__(self, root_dir: str | Path | None = None, policy: RunPolicy | None = None) -> None:
        self.policy = policy or RunPolicy(root=Path(root_dir or Path.cwd()))
        self.root_dir = self.policy.root
        self._tasks: dict[str, BackgroundTask] = {}
        self._closed = False
        self._finalizers: dict[int, _Finalization] = {}
        self._pending_late_cleanups: set[asyncio.Task[None]] = set()

    def _is_active(self, task: BackgroundTask) -> bool:
        state = self._finalizers.get(id(task))
        process = state.process if state is not None else task.process
        if process is not None and process.returncode is None:
            return True
        if state is not None and state.acquisition is not None and not state.acquisition.done():
            return True
        return task.status == "running"

    def _can_evict(self, task: BackgroundTask) -> bool:
        if task.status == "running":
            return False
        state = self._finalizers.get(id(task))
        if state is None:
            return True
        if state.stop_task is not None and not state.stop_task.done():
            return False
        if state.acquisition is not None and not state.acquisition.done():
            return False
        if state.late_cleanup is not None and not state.late_cleanup.done():
            return False
        if state.failed or state.tree_close_failed or state.tree_attach_failed:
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

    def has_pending_cleanup(self) -> bool:
        """Return True if any background task or process finalizer still has unconfirmed cleanup."""
        if self._pending_late_cleanups:
            return True
        for state in self._finalizers.values():
            if state.failed or state.tree_close_failed or state.tree_attach_failed:
                return True
            if state.acquisition is not None and not state.acquisition.done():
                return True
            if state.stop_task is not None and (
                not state.stop_task.done()
                or state.stop_task.cancelled()
                or state.stop_task.exception() is not None
            ):
                return True
            if state.late_cleanup is not None and (
                not state.late_cleanup.done()
                or state.late_cleanup.cancelled()
                or state.late_cleanup.exception() is not None
            ):
                return True
        return any(self._is_active(task) for task in self._tasks.values())

    async def start_task(self, command: str, cwd: str | Path | None = None) -> BackgroundTask:
        from ._launch import admitted_launch

        scope = admitted_launch.get()
        if scope is not None:
            scope.validate(self)
        work_dir = self.policy.command(command, cwd)
        if self._closed:
            raise RuntimeError("Task manager is closed")
        if sum(self._is_active(t) for t in self._tasks.values()) >= self.policy.max_tasks:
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
        from ._invocation import invocation_lifecycle_enabled, invocation_lifecycle_override

        override = invocation_lifecycle_override.get()
        enabled = scope is not None or (
            override if override is not None else invocation_lifecycle_enabled()
        )
        state = _Finalization(task) if enabled else None
        if state is not None:
            self._finalizers[id(task)] = state

        async def acquire_impl() -> None:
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
            if state is not None:
                state.process = task.process
            try:
                task.tree = ProcessTree(task.process.pid)
            except Exception:
                if state is not None:
                    state.tree_attach_failed = True
                    state.cleanup_status = "root_only"
                raise
            if state is not None:
                state.tree = task.tree

        async def acquire() -> None:
            try:
                await acquire_impl()
            except Exception as exc:
                if enabled:
                    task.status = "failed"
                    task.end_time = time.time()
                    task.returncode = -1
                    remaining = max(0, self.policy.max_output_bytes - len(task.buffer))
                    task.buffer.extend(str(exc).encode("utf-8")[:remaining])
                raise

        try:
            if enabled:
                start = asyncio.create_task(acquire())
                assert state is not None
                state.acquisition = start
                await asyncio.shield(start)
                task._reader_task = asyncio.create_task(self._read_stream(task))
            else:
                await acquire()
                task._reader_task = asyncio.create_task(self._read_stream(task))
        except asyncio.CancelledError:
            if enabled:
                self._retain_late_cleanup(task)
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
            if not enabled:
                task.buffer.extend(str(exc).encode("utf-8")[: self.policy.max_output_bytes])
        return task

    def _request_stop(self, task: BackgroundTask) -> asyncio.Task[None] | None:
        state = self._finalizers.get(id(task))
        if state is None or state.record is not task:
            return None
        stop = state.stop_task
        if stop is not None and stop.done() and (stop.cancelled() or stop.exception() is not None):
            state.stop_task = None
        if state.stop_task is None:
            state.stop_task = asyncio.create_task(self._perform_stop(task, state))
            self._pending_late_cleanups.add(state.stop_task)
            state.stop_task.add_done_callback(self._observe_stop)
        return state.stop_task

    def _observe_stop(self, stop: asyncio.Task[None]) -> None:
        self._pending_late_cleanups.discard(stop)
        if stop.cancelled() or stop.exception() is not None:
            # Retrieve failures even after a deadline, retaining the Task result
            # for callers that later join/retry without an unhandled traceback.
            logger.debug("Process finalization incomplete")

    def _retain_late_cleanup(self, task: BackgroundTask) -> None:
        state = self._finalizers.get(id(task))
        stop = self._request_stop(task)
        if state is not None:
            state.late_cleanup = stop

    async def _cleanup_records(self, records: list[BackgroundTask], timeout: float) -> None:
        stops = {stop for task in records if (stop := self._request_stop(task)) is not None}
        if not stops:
            return
        done, pending = await asyncio.wait(stops, timeout=timeout)
        for stop in done:
            try:
                stop.result()
            except (Exception, asyncio.CancelledError):  # noqa: BLE001 - preserve all records
                logger.debug("Process finalization incomplete")
        for record in records:
            state = self._finalizers.get(id(record))
            if state is not None and state.stop_task in pending:
                state.late_cleanup = state.stop_task
                logger.debug("Process cleanup pending")

    async def _stop_owned_record(self, task: BackgroundTask) -> None:
        stop = self._request_stop(task)
        if stop is None:
            return
        done, _ = await asyncio.wait({stop}, timeout=self._acquisition_settle_seconds)
        if not done:
            self._retain_late_cleanup(task)
            return
        await asyncio.shield(stop)

    async def _perform_stop(self, task: BackgroundTask, state: _Finalization) -> None:
        if state.acquisition is not None:
            current = asyncio.current_task()
            before = current.cancelling() if current is not None else 0
            try:
                await asyncio.shield(state.acquisition)
            except asyncio.CancelledError:
                if current is not None and current.cancelling() > before:
                    raise
                logger.debug("Process acquisition incomplete")
            except Exception:  # noqa: BLE001 - acquisition failure already published
                logger.debug("Process acquisition incomplete")
        if state.process is not None and task._reader_task is None:
            task._reader_task = asyncio.create_task(self._read_stream(task))
        natural = state.process is not None and state.process.returncode is not None
        if not natural and task.status == "running":
            state.stop_requested = True
        try:
            await self._finalize_process(task)
        except Exception:
            if task._reader_task is not None and not task._reader_task.done():
                task._reader_task.cancel()
                await asyncio.gather(task._reader_task, return_exceptions=True)
            raise
        if task._reader_task is not None:
            await asyncio.shield(asyncio.gather(task._reader_task, return_exceptions=True))
        if state.process is None:
            if task.status == "running":
                task.status = "killed"
            if task.end_time is None:
                task.end_time = time.time()
        elif state.process.returncode is not None:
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
            state.cleanup_status = (
                "root_only" if (state.tree_close_failed or state.tree_attach_failed) else "verified"
            )
        except Exception:
            state.failed = True
            state.cleanup_status = "unconfirmed"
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

    def _record_interrupted_drain(self, task: BackgroundTask, reader: asyncio.Task[bool]) -> None:
        if id(task) not in self._finalizers:
            return
        if reader.done() and not reader.cancelled() and reader.exception() is None:
            task.truncated = reader.result()
        else:
            task.truncated = True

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
            self._record_interrupted_drain(task, reader)
        except asyncio.CancelledError:
            task.status = "killed"
            self._record_interrupted_drain(task, reader)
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
        state = self._finalizers.get(id(task))
        confirmed = not (
            task.process is None and task._reader_task is None and task.status == "running"
        )
        if state is not None:
            confirmed = task.process is None or task.process.returncode is not None
            confirmed = (
                confirmed
                and not state.failed
                and not state.tree_close_failed
                and not state.tree_attach_failed
            )
            confirmed = confirmed and (state.acquisition is None or state.acquisition.done())
            confirmed = confirmed and (state.stop_task is None or state.stop_task.done())
        if not confirmed:
            return {
                "success": False,
                "task_id": task_id,
                "status": task.status,
                "error": "Process cleanup is incomplete",
            }
        return {"success": True, "task_id": task_id, "status": task.status}

    async def cleanup_all(self) -> None:
        self._closed = True
        records = list(self._tasks.values())
        enabled = [task for task in records if id(task) in self._finalizers]
        await self._cleanup_records(enabled, self._acquisition_settle_seconds)
        for task in records:
            if id(task) in self._finalizers:
                continue
            if task._reader_task:
                if not task._reader_task.done():
                    task._reader_task.cancel()
                await asyncio.gather(task._reader_task, return_exceptions=True)
            if task.process is not None:
                await self._stop_process(task)
                if task.process.stdin:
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
