"""Characterize session process ownership before invocation cleanup changes."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

from agentcli.agent.events import StepResultEvent
from agentcli.agent.loop import AgentLoop
from agentcli.agent.reflector import DefaultReflector
from agentcli.agent.registry import ToolRegistry
from agentcli.agent.tasks import BackgroundTask
from agentcli.policy import RunPolicy
from agentcli.runtime import RunContext
from agentcli.subagents.base import SubAgentResult, SubAgentTask, SubAgentType


class LaunchPlanner:
    async def run(self, task: SubAgentTask) -> SubAgentResult:
        command = f'"{sys.executable}" -u -c "print(123, flush=True); print(input())"'
        return SubAgentResult(
            task.id,
            SubAgentType.PLANNER,
            True,
            {
                "plan": [
                    {
                        "agent_type": "task_manager",
                        "payload": {
                            "action": "run",
                            "command": command,
                        },
                    }
                ]
            },
        )


async def wait_ready(task: BackgroundTask) -> None:
    async with asyncio.timeout(10):
        while "123" not in task.output_lines:
            assert task.status == "running"
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["0", "1"])
async def test_stream_close_preserves_session_processes_and_distinct_owners(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", flag)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    )
    manager = registry.context.tasks
    retained = BackgroundTask("unrelated", "inert", str(tmp_path), status="completed")
    retained.returncode = 0
    manager._tasks[retained.id] = retained
    launched: list[BackgroundTask] = []
    loop = AgentLoop(
        "launch interactive process",
        registry,
        LaunchPlanner(),
        DefaultReflector(),
        run_id="same-public-id",
    )
    try:
        for _ in range(2):
            stream = loop.run()
            try:
                async with asyncio.timeout(10):
                    async for event in stream:
                        if isinstance(event, StepResultEvent):
                            assert event.result is not None
                            assert event.result.success
                            break
            finally:
                await stream.aclose()
            candidates = [
                t for t in manager._tasks.values() if t is not retained and t not in launched
            ]
            assert len(candidates) == 1
            child = candidates[0]
            launched.append(child)
            await wait_ready(child)
            assert child.process is not None
            assert child.process.returncode is None
            assert manager.get_status(child.id)["status"] == "running"
            assert child.owner_run_id and child.owner_run_id != loop.run_id
            assert manager.get_task(retained.id) is retained
            assert retained.owner_run_id is None
            assert retained.status == "completed" and retained.returncode == 0
        assert launched[0].owner_run_id != launched[1].owner_run_id
        for child in launched:
            assert (await manager.send_input(child.id, "finished"))["success"]
            assert child._reader_task is not None
            await asyncio.wait_for(asyncio.shield(child._reader_task), timeout=10)
            detail: dict[str, Any] = manager.get_logs(child.id)
            assert detail["status"] == "completed" and detail["returncode"] == 0
            assert "finished" in detail["lines"]
            assert manager.get_task(child.id) is child
    finally:
        await manager.cleanup_all()
        for child in manager._tasks.values():
            if child.process is not None:
                assert child.process.returncode is not None
            if child._reader_task is not None:
                assert child._reader_task.done()


@pytest.mark.asyncio
async def test_explicit_cancel_then_close_stops_only_invocation_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    )
    manager = registry.context.tasks
    loop = AgentLoop("launch", registry, LaunchPlanner(), DefaultReflector())
    stream = loop.run()
    try:
        async with asyncio.timeout(10):
            async for event in stream:
                if isinstance(event, StepResultEvent):
                    assert event.result is not None and event.result.success
                    break
        launched = list(manager._tasks.values())
        assert len(launched) == 1
        child = launched[0]
        await wait_ready(child)
        assert child.process is not None and child.process.returncode is None
        loop.cancel()
        await asyncio.wait_for(stream.aclose(), 10)
        assert child.process.returncode is not None
        assert child.status == "killed"
        assert not manager._closed
    finally:
        await stream.aclose()
        await manager.cleanup_all()
        for child in manager._tasks.values():
            if child.process is not None:
                assert child.process.returncode is not None
            if child._reader_task is not None:
                assert child._reader_task.done()


@pytest.mark.asyncio
async def test_cancel_preserves_prior_same_public_id_and_ownerless_processes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    )
    manager = registry.context.tasks
    loop = AgentLoop("launch", registry, LaunchPlanner(), DefaultReflector(), run_id="shared-id")
    ownerless = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    launched: list[BackgroundTask] = []
    try:
        for cancel in (False, True):
            stream = loop.run()
            try:
                async for event in stream:
                    if isinstance(event, StepResultEvent):
                        break
                child = next(
                    t for t in manager._tasks.values() if t is not ownerless and t not in launched
                )
                launched.append(child)
                await wait_ready(child)
                if cancel:
                    child.id = "forged-public-id"
                    child.owner_run_id = None
                    loop.cancel()
            finally:
                await asyncio.wait_for(stream.aclose(), 10)
        assert launched[1].process is not None and launched[1].process.returncode is not None
        assert launched[0].process is not None and launched[0].process.returncode is None
        assert ownerless.process is not None and ownerless.process.returncode is None
        assert not manager._closed
        assert (await manager.send_input(ownerless.id, "done"))["success"]
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cancel_during_spawn_settles_admitted_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "-u" in args:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    )
    loop = AgentLoop("launch", registry, LaunchPlanner(), DefaultReflector())

    async def consume() -> None:
        async for _ in loop.run():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        loop.cancel()
        await asyncio.sleep(0)
        loop.cancel()
        pending_done, _ = await asyncio.wait({consumer}, timeout=0.05)
        assert not pending_done
        release.set()
        done, _ = await asyncio.wait({consumer}, timeout=10)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        records = list(registry.context.tasks._tasks.values())
        assert len(records) == 1
        assert records[0].process is not None and records[0].process.returncode is not None
        assert records[0].end_time is not None
    finally:
        release.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await registry.context.tasks.cleanup_all()


@pytest.mark.asyncio
async def test_external_cancel_after_launch_stops_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered = asyncio.Event()

    class Reflector(DefaultReflector):
        async def areflect(
            self, goal: str, plan: list[dict[str, Any]], results: list[SubAgentResult]
        ) -> Any:
            entered.set()
            await asyncio.Event().wait()

    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    )
    loop = AgentLoop("launch", registry, LaunchPlanner(), Reflector())

    async def consume() -> None:
        async for _ in loop.run():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 10)
        consumer.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=10)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        child = next(iter(registry.context.tasks._tasks.values()))
        assert child.process is not None and child.process.returncode is not None
        assert child.end_time is not None
    finally:
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await registry.context.tasks.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows owned Job descendants")
async def test_invocation_cancel_reaps_windows_parent_and_descendant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    from ctypes import wintypes

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    code = "import subprocess,sys; child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); print(child.pid,flush=True); input()"

    class DescendantPlanner(LaunchPlanner):
        async def run(self, task: SubAgentTask) -> SubAgentResult:
            result = await super().run(task)
            assert result.output is not None
            result.output["plan"][0]["payload"]["command"] = f'"{sys.executable}" -u -c "{code}"'
            return result

    if sys.platform != "win32":
        return
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    loop = AgentLoop("launch", registry, DescendantPlanner(), DefaultReflector())
    stream = loop.run()
    handle: Any = None
    try:
        async for event in stream:
            if isinstance(event, StepResultEvent):
                assert event.result is not None and event.result.success
                break
        child = next(iter(registry.context.tasks._tasks.values()))
        async with asyncio.timeout(10):
            while not child.output_lines:
                await asyncio.sleep(0.01)
        pid = int(child.output_lines[0])
        handle = kernel.OpenProcess(0x100001, False, pid)
        assert handle
        loop.cancel()
        await asyncio.wait_for(stream.aclose(), 10)
        assert child.process is not None and child.process.returncode is not None
        assert kernel.WaitForSingleObject(handle, 5000) == 0
    finally:
        await stream.aclose()
        await registry.context.tasks.cleanup_all()
        if handle:
            if kernel.WaitForSingleObject(handle, 0) != 0:
                kernel.TerminateProcess(handle, 1)
                kernel.WaitForSingleObject(handle, 5000)
            kernel.CloseHandle(handle)


@pytest.mark.asyncio
async def test_stalled_spawn_has_deadline_and_retained_late_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "-u" in args:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    loop = AgentLoop("launch", registry, LaunchPlanner(), DefaultReflector())

    async def consume() -> None:
        async for _ in loop.run():
            pass

    consumer = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert loop._invocation_lifecycle is not None
        scope = loop._invocation_lifecycle.launch_scope
        assert scope is not None
        scope.settle_seconds = 0.05
        loop.cancel()
        done, _ = await asyncio.wait({consumer}, timeout=0.5)
        assert done == {consumer}
        with pytest.raises(asyncio.CancelledError):
            await consumer
        manager = registry.context.tasks
        child = next(iter(manager._tasks.values()))
        state = manager._finalizers[id(child)]
        assert state.late_cleanup is not None and not state.late_cleanup.done()
        assert not manager._can_evict(child)
        release.set()
        await asyncio.wait_for(asyncio.shield(state.late_cleanup), 10)
        assert child.process is not None and child.process.returncode is not None
        assert child.end_time is not None
    finally:
        release.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await registry.context.tasks.cleanup_all()


@pytest.mark.asyncio
async def test_closed_admission_cannot_evict_unrelated_completed_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.agent._launch import LaunchScope, admitted_launch

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    registry = ToolRegistry(
        context=RunContext(
            policy=RunPolicy(root=tmp_path, allow_execution=True, max_retained_tasks=1)
        )
    )
    manager = registry.context.tasks
    retained = BackgroundTask("retained", "inert", str(tmp_path), status="completed")
    manager._tasks[retained.id] = retained
    scope = LaunchScope(manager, "private-owner")
    scope.closed = True
    token = admitted_launch.set(scope)
    try:
        with pytest.raises(RuntimeError, match="closed"):
            await manager.start_task(f'"{sys.executable}" -c "pass"')
        assert manager.get_task(retained.id) is retained
    finally:
        admitted_launch.reset(token)
        await manager.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("shutdown", [False, True])
async def test_public_stop_pending_spawn_retains_late_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shutdown: bool
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "-u" in args:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    manager = registry.context.tasks
    manager._acquisition_settle_seconds = 0.05
    loop = AgentLoop("launch", registry, LaunchPlanner(), DefaultReflector())
    stream = loop.run()

    async def advance() -> None:
        async for event in stream:
            if isinstance(event, StepResultEvent):
                break

    consumer = asyncio.create_task(advance())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        child = next(iter(manager._tasks.values()))
        if shutdown:
            await asyncio.wait_for(manager.cleanup_all(), 2.0)
        else:
            await asyncio.wait_for(manager.kill_task(child.id), 2.0)
        assert child.status == "running" and child.end_time is None
        state = manager._finalizers[id(child)]
        assert state.late_cleanup is not None and not state.late_cleanup.done()
        release.set()
        await asyncio.wait_for(consumer, 10)
        await asyncio.wait_for(asyncio.shield(state.late_cleanup), 10)
        assert child.process is not None and child.process.returncode is not None
        assert child.status == "killed" and child.end_time is not None
    finally:
        release.set()
        if not consumer.done():
            consumer.cancel()
        await asyncio.gather(consumer, return_exceptions=True)
        await stream.aclose()
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_concurrent_public_kills_join_before_terminal_reply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    ).context.tasks
    original = task_module.terminate
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(process: asyncio.subprocess.Process, tree: Any) -> None:
        entered.set()
        await release.wait()
        await original(process, tree)

    monkeypatch.setattr(task_module, "terminate", gated)
    child = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    first = asyncio.create_task(manager.kill_task(child.id))
    second: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(manager.kill_task(child.id))
        done, _ = await asyncio.wait({second}, timeout=0.05)
        assert not done
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 10)
        assert child.process is not None and child.process.returncode is not None
        assert child.end_time is not None and child.status == "killed"
    finally:
        release.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_public_kill_retries_failed_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    ).context.tasks
    original = task_module.terminate
    calls = 0

    async def fail_once(process: asyncio.subprocess.Process, tree: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("controlled failure")
        await original(process, tree)

    child = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    assert child._reader_task is not None
    child._reader_task.cancel()
    await asyncio.gather(child._reader_task, return_exceptions=True)
    monkeypatch.setattr(task_module, "terminate", fail_once)
    try:
        with pytest.raises(TimeoutError):
            await manager.kill_task(child.id)
        reply = await manager.kill_task(child.id)
        assert reply["success"]
        assert child.end_time is not None and child.returncode is not None
        assert child.status == "killed"
        assert calls == 2
    finally:
        monkeypatch.setattr(task_module, "terminate", original)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_registry_timeout_settles_admitted_launch_without_invocation_cancel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.agent._launch import LaunchScope, invocation_launch

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "-u" in args:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True, timeout_seconds=2))
    )
    manager = registry.context.tasks
    scope = LaunchScope(manager, "inv-timeout")
    scope.settle_seconds = 0.05
    token = invocation_launch.set(scope)
    try:
        result = await registry.execute(
            "task_manager",
            {"action": "run", "command": f'"{sys.executable}" -u -c "input()"'},
        )
        assert not result.success
        assert not scope.closed
        assert entered.is_set()
        assert len(scope.records) == 1
        child = scope.records[0]
        state = manager._finalizers[id(child)]
        assert state.late_cleanup is not None
        release.set()
        await asyncio.wait_for(asyncio.shield(state.late_cleanup), 10)
        assert child.process is not None and child.process.returncode is not None
        assert child.status == "killed" and child.end_time is not None
    finally:
        release.set()
        invocation_launch.reset(token)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cleanup_all_tracks_and_bounds_late_cleanup_on_acquisition_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.agent._launch import LaunchScope, admitted_launch

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        if "-u" in args:
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    registry = ToolRegistry(
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
    )
    manager = registry.context.tasks
    manager._acquisition_settle_seconds = 0.05
    scope = LaunchScope(manager, "inv-cleanup-bound")
    token = admitted_launch.set(scope)
    starter = asyncio.create_task(manager.start_task(f'"{sys.executable}" -u -c "input()"'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        child = scope.records[0]
        await asyncio.wait_for(manager.cleanup_all(), 2.0)
        state = manager._finalizers[id(child)]
        assert state.late_cleanup is not None and not state.late_cleanup.done()
        assert state.late_cleanup in manager._pending_late_cleanups
        release.set()
        await asyncio.wait_for(asyncio.shield(state.late_cleanup), 10)
        assert state.late_cleanup not in manager._pending_late_cleanups
        assert child.process is not None and child.process.returncode is not None
        assert child.status == "killed" and child.end_time is not None
    finally:
        release.set()
        admitted_launch.reset(token)
        await asyncio.gather(starter, return_exceptions=True)
        await manager.cleanup_all()
