"""Single finalizer ownership tests for the enabled task-manager adapter."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

import agentcli.agent.tasks as task_module
from agentcli.agent.tasks import TaskManager
from agentcli.policy import RunPolicy


@pytest.mark.asyncio
async def test_overlapping_finalizer_waiters_share_cleanup_after_one_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    original = task_module.terminate
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def blocked_terminate(process: asyncio.subprocess.Process, tree: Any) -> None:
        nonlocal calls
        calls += 1
        entered.set()
        await release.wait()
        await original(process, tree)

    monkeypatch.setattr(task_module, "terminate", blocked_terminate)
    task = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    waiters: list[asyncio.Task[None]] = []
    try:
        first = asyncio.create_task(manager._finalize_process(task))
        waiters.append(first)
        await asyncio.wait_for(entered.wait(), 5)
        second = asyncio.create_task(manager._finalize_process(task))
        waiters.append(second)
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        await asyncio.wait_for(second, 10)
        assert task.process is not None and task.process.returncode is not None
        assert task._reader_task is not None
        await asyncio.wait_for(asyncio.shield(task._reader_task), 10)
        await manager.cleanup_all()
        assert calls == 1
    finally:
        release.set()
        await asyncio.gather(*waiters, return_exceptions=True)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_tree_close_precedes_pipe_eof_join(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original_tree = task_module.ProcessTree
    original_drain = task_module.drain
    tree_closed = asyncio.Event()
    closes = 0

    class RecordedTree:
        def __init__(self, pid: int) -> None:
            self.tree = original_tree(pid)

        def _close_checked(self) -> None:
            self.close()

        def close(self) -> None:
            nonlocal closes
            closes += 1
            self.tree.close()
            tree_closed.set()

    async def delayed_eof(
        reader: asyncio.StreamReader | None, buffer: bytearray, limit: int
    ) -> bool:
        truncated = await original_drain(reader, buffer, limit)
        # Model EOF held by an inherited pipe until its owned tree closes.
        await tree_closed.wait()
        return truncated

    monkeypatch.setattr(task_module, "ProcessTree", RecordedTree)
    monkeypatch.setattr(task_module, "drain", delayed_eof)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    try:
        task = await manager.start_task(f'"{sys.executable}" -u -c "print(123)"')
        assert task._reader_task is not None
        await asyncio.wait_for(asyncio.shield(task._reader_task), 10)
        assert task.status == "completed" and task.returncode == 0
        assert "123" in task.output_lines
        await manager.cleanup_all()
        assert closes == 1
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_failed_finalizer_can_retry_and_manager_continues(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    original = task_module.terminate
    calls = 0

    async def fail_once(process: asyncio.subprocess.Process, tree: Any) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise TimeoutError("synthetic-private-finalizer-marker")
        await original(process, tree)

    monkeypatch.setattr(task_module, "terminate", fail_once)
    children = [await manager.start_task(f'"{sys.executable}" -u -c "input()"') for _ in range(2)]
    try:
        with pytest.raises(TimeoutError):
            await manager._finalize_process(children[0])
        await asyncio.wait_for(manager.cleanup_all(), 15)
        assert all(
            child.process is not None and child.process.returncode is not None for child in children
        )
        assert all(
            child._reader_task is not None and child._reader_task.done() for child in children
        )
    finally:
        monkeypatch.setattr(task_module, "terminate", original)
        for child in children:
            if child.process is not None:
                await original(child.process, child.tree)
        try:
            await manager.cleanup_all()
        except TimeoutError:
            pass


@pytest.mark.asyncio
async def test_retention_keeps_record_until_monitor_and_cleanup_settle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = TaskManager(
        policy=RunPolicy(root=tmp_path, allow_execution=True, max_retained_tasks=1)
    )
    original = task_module.terminate
    entered = asyncio.Event()
    release = asyncio.Event()

    async def gated(process: asyncio.subprocess.Process, tree: Any) -> None:
        entered.set()
        await release.wait()
        await original(process, tree)

    monkeypatch.setattr(task_module, "terminate", gated)
    child = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    assert child._reader_task is not None
    await asyncio.sleep(0)
    stop = asyncio.create_task(manager.kill_task(child.id))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(ValueError, match="retention"):
            await manager.start_task(f'"{sys.executable}" -c "pass"')
        assert manager.get_task(child.id) is child
    finally:
        release.set()
        await asyncio.wait_for(stop, 10)
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_shutdown_failure_isolated_and_diagnostic_scrubbed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    original = task_module.terminate
    children = [await manager.start_task(f'"{sys.executable}" -u -c "input()"') for _ in range(2)]
    first = children[0]

    async def selective_failure(process: asyncio.subprocess.Process, tree: Any) -> None:
        if process is first.process:
            raise TimeoutError("synthetic-private-finalizer-marker")
        await original(process, tree)

    monkeypatch.setattr(task_module, "terminate", selective_failure)
    try:
        with caplog.at_level("DEBUG", logger="agentcli.agent.tasks"):
            await asyncio.wait_for(manager.cleanup_all(), 15)
        assert "synthetic-private-finalizer-marker" not in caplog.text
        assert "Process finalization incomplete" in caplog.text
        assert not manager._can_evict(first)
        assert children[1].process is not None and children[1].process.returncode is not None
        assert all(
            child._reader_task is not None and child._reader_task.done() for child in children
        )
    finally:
        monkeypatch.setattr(task_module, "terminate", original)
        await manager.cleanup_all()
        for child in children:
            if child.process is not None:
                await original(child.process, None)


@pytest.mark.asyncio
async def test_tree_close_failure_reaps_root_but_retains_unconfirmed_ownership(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    original_tree = task_module.ProcessTree
    trees: list[Any] = []
    closes = 0

    class FailingTree:
        def __init__(self, pid: int) -> None:
            self.real_tree = original_tree(pid)
            trees.append(self.real_tree)

        def _close_checked(self) -> None:
            self.close()

        def close(self) -> None:
            nonlocal closes
            closes += 1
            raise OSError("synthetic-private-tree-marker")

    monkeypatch.setattr(task_module, "ProcessTree", FailingTree)
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    child = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    try:
        with caplog.at_level("DEBUG", logger="agentcli.agent.tasks"):
            await asyncio.wait_for(manager._finalize_process(child), 10)
            assert child._reader_task is not None
            await asyncio.wait_for(asyncio.shield(child._reader_task), 10)
            await manager.cleanup_all()
        assert child.process is not None and child.process.returncode is not None
        assert not manager._can_evict(child)
        assert closes == 1
        assert "synthetic-private-tree-marker" not in caplog.text
        assert "Process tree ownership unconfirmed" in caplog.text
    finally:
        for tree in trees:
            tree.close()
        if child.process is not None:
            await task_module.terminate(child.process, None)
        await manager.cleanup_all()


@pytest.mark.parametrize("checked", [False, True])
def test_windows_zero_close_result_preserves_authority_only_on_checked_path(
    monkeypatch: pytest.MonkeyPatch, checked: bool
) -> None:
    from types import SimpleNamespace

    import agentcli.processes as process_module

    calls: list[int] = []

    def native_zero(handle: int) -> int:
        calls.append(handle)
        return 0

    tree = process_module.ProcessTree.__new__(process_module.ProcessTree)
    tree.handle = 123
    monkeypatch.setattr(tree, "kernel", SimpleNamespace(CloseHandle=native_zero), raising=False)
    monkeypatch.setattr(process_module, "sys", SimpleNamespace(platform="win32"))
    if checked:
        with pytest.raises(OSError):
            tree._close_checked()
        assert tree.handle == 123
    else:
        tree.close()
        assert tree.handle is None
    assert calls == [123]


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "win32", reason="Windows native handle contract")
async def test_native_zero_keeps_handle_and_reaps_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from types import SimpleNamespace

    monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "1")
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    child = await manager.start_task(f'"{sys.executable}" -u -c "input()"')
    if sys.platform != "win32":
        return
    assert child.tree is not None
    tree = child.tree
    kernel = tree.kernel
    handle = tree.handle
    calls = 0

    def native_zero(value: Any) -> int:
        nonlocal calls
        assert value == handle
        calls += 1
        return 0

    monkeypatch.setattr(tree, "kernel", SimpleNamespace(CloseHandle=native_zero))
    try:
        with caplog.at_level("DEBUG", logger="agentcli.agent.tasks"):
            await manager._finalize_process(child)
            assert child._reader_task is not None
            await asyncio.wait_for(asyncio.shield(child._reader_task), 10)
            await manager.cleanup_all()
        assert child.process is not None and child.process.returncode is not None
        assert tree.handle == handle and handle is not None
        assert not manager._can_evict(child)
        assert calls == 1
        assert "Process tree ownership unconfirmed" in caplog.text
    finally:
        monkeypatch.setattr(tree, "kernel", kernel)
        tree.close()
        await manager.cleanup_all()
