from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, cast

import pytest

from agentcli.agent.tasks import TaskManager
from agentcli.policy import RunPolicy


@pytest.mark.asyncio
async def test_standalone_pending_spawn_kill_is_incomplete_until_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    manager._acquisition_settle_seconds = 0.05
    start = asyncio.create_task(manager.start_task(f'"{sys.executable}" -u -c "input()"'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        record = next(iter(manager._tasks.values()))
        reply = await asyncio.wait_for(manager.kill_task(record.id), 2)
        assert reply["success"] is False
        assert record.status == "running" and record.end_time is None
        release.set()
        await asyncio.wait_for(start, 5)
        state = manager._finalizers[id(record)]
        assert state.stop_task is not None
        await asyncio.wait_for(asyncio.shield(state.stop_task), 5)
        assert record.process is not None and record.process.returncode is not None
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_group_shutdown_one_deadline_for_multiple_pending_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    release = asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    manager._acquisition_settle_seconds = 0.08
    starts = [
        asyncio.create_task(manager.start_task(f'"{sys.executable}" -u -c "input()"'))
        for _ in range(3)
    ]
    try:
        await asyncio.sleep(0.01)
        await asyncio.wait_for(manager.cleanup_all(), 0.18)
        assert all(
            manager._finalizers[id(record)].stop_task is not None
            for record in manager._tasks.values()
        )
    finally:
        release.set()
        await asyncio.gather(*starts, return_exceptions=True)
        manager._acquisition_settle_seconds = 5
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_natural_exit_while_draining_keeps_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(reader: asyncio.StreamReader | None, buffer: bytearray, limit: int) -> bool:
        result = await original(reader, buffer, limit)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(task_module, "drain", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    record = await manager.start_task(f'"{sys.executable}" -u -c "print(123); exit(7)"')
    stop: asyncio.Task[dict[str, Any]] | None = None
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert record.process is not None
        async with asyncio.timeout(5):
            while record.process.returncode is None:
                await asyncio.sleep(0.01)
        assert record.process.returncode == 7
        stop = asyncio.create_task(manager.kill_task(record.id))
        done, _ = await asyncio.wait({stop}, timeout=0.05)
        assert not done
        release.set()
        assert (await asyncio.wait_for(stop, 5))["success"]
        assert record.status == "failed" and record.returncode == 7
        assert "123" in record.output_lines and record.end_time is not None
    finally:
        release.set()
        if stop is not None:
            await asyncio.gather(stop, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_failed_tracked_acquisition_publishes_failure_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered, release = asyncio.Event(), asyncio.Event()

    async def fail(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        entered.set()
        await release.wait()
        raise OSError("controlled-acquisition-error")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    manager._acquisition_settle_seconds = 0.05
    start = asyncio.create_task(manager.start_task("missing-command"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        record = next(iter(manager._tasks.values()))
        reply = await manager.kill_task(record.id)
        assert reply["success"] is False
        release.set()
        await asyncio.wait_for(start, 5)
        state = manager._finalizers[id(record)]
        assert state.stop_task is not None
        await asyncio.wait_for(asyncio.shield(state.stop_task), 5)
        assert record.status == "failed" and record.returncode == -1
        assert record.end_time is not None
        assert bytes(record.buffer).count(b"controlled-acquisition-error") == 1
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("invocation", [False, True])
async def test_group_deadline_attempts_all_records_with_blocked_reader_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, invocation: bool
) -> None:
    import agentcli.agent.tasks as task_module
    from agentcli.agent._launch import LaunchScope

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    release = asyncio.Event()

    async def gated(reader: asyncio.StreamReader | None, buffer: bytearray, limit: int) -> bool:
        try:
            result = await original(reader, buffer, limit)
            await release.wait()
            return result
        except asyncio.CancelledError:
            await release.wait()
            return False

    monkeypatch.setattr(task_module, "drain", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=8))
    manager._acquisition_settle_seconds = 0.08
    records = [await manager.start_task(f'"{sys.executable}" -u -c "input()"') for _ in range(2)]
    scope = LaunchScope(manager, "owned-test")
    scope.records.extend(records)
    scope.settle_seconds = 0.08
    try:
        await asyncio.sleep(0.01)
        await asyncio.wait_for(scope.close() if invocation else manager.cleanup_all(), 0.5)
        assert all(manager._finalizers[id(record)].cleanup is not None for record in records)
        assert all(manager._finalizers[id(record)].stop_task is not None for record in records)
    finally:
        release.set()
        manager._acquisition_settle_seconds = 5
        await manager.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["0", "1"])
async def test_failed_acquisition_output_single_and_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", flag)
    marker = "failure-marker-" * 100

    async def fail(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        raise OSError(marker)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    manager = TaskManager(
        policy=RunPolicy(root=tmp_path, allow_execution=True, max_output_bytes=128)
    )
    record = await manager.start_task("missing-command")
    assert bytes(record.buffer) == marker.encode()[:128]
    assert len(record.buffer) <= 128
    await manager.cleanup_all()


@pytest.mark.asyncio
async def test_live_stop_preserves_output_before_reader_consumes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(reader: asyncio.StreamReader | None, buffer: bytearray, limit: int) -> bool:
        entered.set()
        await release.wait()
        return await original(reader, buffer, limit)

    monkeypatch.setattr(task_module, "drain", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    manager._acquisition_settle_seconds = 0.05
    record = await manager.start_task(f'"{sys.executable}" -u -c "print(123,flush=True); input()"')
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert record.process is not None and record.process.stdout is not None
        async with asyncio.timeout(5):
            while not cast(Any, record.process.stdout)._buffer:
                await asyncio.sleep(0.01)
        assert record.process.returncode is None
        assert (await manager.kill_task(record.id))["success"] is False
        release.set()
        state = manager._finalizers[id(record)]
        assert state.stop_task is not None
        await asyncio.wait_for(asyncio.shield(state.stop_task), 5)
        assert "123" in record.output_lines
    finally:
        release.set()
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_cancelled_stop_during_acquisition_can_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = asyncio.create_subprocess_exec
    entered, release = asyncio.Event(), asyncio.Event()

    async def gated(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        entered.set()
        await release.wait()
        return await original(*args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    start = asyncio.create_task(manager.start_task(f'"{sys.executable}" -u -c "input()"'))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        record = next(iter(manager._tasks.values()))
        stop = manager._request_stop(record)
        assert stop is not None
        await asyncio.sleep(0)
        stop.cancel()
        await asyncio.gather(stop, return_exceptions=True)
        assert stop.cancelled()
        assert record.status == "running" and record.end_time is None
        retried = manager._request_stop(record)
        assert retried is not None and retried is not stop
        release.set()
        await asyncio.wait_for(start, 5)
        await asyncio.wait_for(asyncio.shield(retried), 5)
        assert record.process is not None and record.process.returncode is not None
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_monitor_timeout_marks_unconsumed_output_truncated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    release = asyncio.Event()

    async def gated(reader: asyncio.StreamReader | None, buffer: bytearray, limit: int) -> bool:
        await release.wait()
        return await original(reader, buffer, limit)

    monkeypatch.setattr(task_module, "drain", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    record = await manager.start_task(f'"{sys.executable}" -u -c "print(123,flush=True); input()"')
    manager.policy = replace(manager.policy, timeout_seconds=0.2)
    try:
        assert record._reader_task is not None
        await asyncio.wait_for(asyncio.shield(record._reader_task), 5)
        assert record.status == "timed_out" and record.truncated
        assert record.process is not None and record.process.returncode is not None
    finally:
        release.set()
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_eviction_after_failed_acquisition_cannot_republish_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    entered, release = asyncio.Event(), asyncio.Event()
    marker = "evicted-failure-" * 100

    async def fail(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        entered.set()
        await release.wait()
        raise OSError(marker)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fail)
    manager = TaskManager(
        policy=RunPolicy(
            root=tmp_path, allow_execution=True, max_output_bytes=128, max_retained_tasks=1
        )
    )
    start = asyncio.create_task(manager.start_task("missing-command"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        record = next(iter(manager._tasks.values()))
        state = manager._finalizers[id(record)]
        assert state.acquisition is not None
        evicted = asyncio.Event()

        def evict(done: asyncio.Task[None]) -> None:
            assert done.done() and manager._can_evict(record)
            # Replay the exact synchronous retention removal between Task
            # failure publication and resumption of its shielded caller.
            removed = manager._tasks.pop(record.id)
            manager._finalizers.pop(id(removed), None)
            evicted.set()

        state.acquisition.add_done_callback(evict)
        release.set()
        returned = await asyncio.wait_for(start, 5)
        assert evicted.is_set() and returned is record
        assert bytes(record.buffer) == marker.encode()[:128]
        assert len(record.buffer) <= 128
    finally:
        release.set()
        await asyncio.gather(start, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_timeout_while_joining_reader_after_natural_exit_marks_truncation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from dataclasses import replace

    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    entered, release = asyncio.Event(), asyncio.Event()
    drain_task: asyncio.Task[Any] | None = None

    async def gated(reader: asyncio.StreamReader | None, buffer: bytearray, limit: int) -> bool:
        nonlocal drain_task
        drain_task = asyncio.current_task()
        result = await original(reader, buffer, limit)
        entered.set()
        await release.wait()
        return result

    monkeypatch.setattr(task_module, "drain", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    record = await manager.start_task(f'"{sys.executable}" -u -c "print(123); exit(0)"')
    manager.policy = replace(manager.policy, timeout_seconds=0.4)
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert record.process is not None
        async with asyncio.timeout(5):
            while record.process.returncode is None:
                await asyncio.sleep(0.01)
        assert record._reader_task is not None and not record._reader_task.done()
        async with asyncio.timeout(5):
            while cast(Any, record._reader_task)._fut_waiter is not drain_task:
                await asyncio.sleep(0)
        await asyncio.wait_for(asyncio.shield(record._reader_task), 5)
        assert record.process.returncode == 0
        assert record.status == "timed_out" and record.truncated
        assert "123" in record.output_lines
    finally:
        release.set()
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_monitor_cancel_after_successful_drain_preserves_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original = task_module.drain
    record: Any = None

    async def completing(
        reader: asyncio.StreamReader | None, buffer: bytearray, limit: int
    ) -> bool:
        current = asyncio.current_task()
        assert current is not None

        def cancel_monitor(done: asyncio.Task[Any]) -> None:
            assert record._reader_task is not None
            record._reader_task.cancel()

        current.add_done_callback(cancel_monitor)
        return await original(reader, buffer, limit)

    monkeypatch.setattr(task_module, "drain", completing)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    record = await manager.start_task(f'"{sys.executable}" -u -c "print(123)"')
    try:
        assert record._reader_task is not None
        await asyncio.wait_for(asyncio.gather(record._reader_task, return_exceptions=True), 5)
        assert "123" in record.output_lines
        assert not record.truncated
        assert record.process is not None and record.process.returncode is not None
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_failed_tree_attachment_holds_capacity_until_root_reaped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agentcli.agent.tasks as task_module

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original_tree, original_terminate = task_module.ProcessTree, task_module.terminate
    entered, release = asyncio.Event(), asyncio.Event()

    def failed_tree(pid: int) -> Any:
        raise OSError("controlled-tree-attachment-failure")

    async def gated(process: asyncio.subprocess.Process, tree: Any) -> None:
        entered.set()
        await release.wait()
        await original_terminate(process, tree)

    monkeypatch.setattr(task_module, "ProcessTree", failed_tree)
    monkeypatch.setattr(task_module, "terminate", gated)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True, max_tasks=1))
    start = asyncio.create_task(manager.start_task(f'"{sys.executable}" -u -c "input()"'))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        record = next(iter(manager._tasks.values()))
        assert record.status == "failed"
        assert record.process is not None and record.process.returncode is None
        with pytest.raises(ValueError, match="Active task limit"):
            await manager.start_task(f'"{sys.executable}" -u -c "input()"')
        release.set()
        await asyncio.wait_for(start, 5)
        assert record.process.returncode is not None
        monkeypatch.setattr(task_module, "ProcessTree", original_tree)
        next_record = await manager.start_task(f'"{sys.executable}" -u -c "print(456)"')
        assert next_record._reader_task is not None
        await asyncio.wait_for(asyncio.shield(next_record._reader_task), 5)
        assert next_record.status == "completed" and next_record.returncode == 0
    finally:
        release.set()
        monkeypatch.setattr(task_module, "ProcessTree", original_tree)
        monkeypatch.setattr(task_module, "terminate", original_terminate)
        await asyncio.gather(start, return_exceptions=True)
        await manager.cleanup_all()
