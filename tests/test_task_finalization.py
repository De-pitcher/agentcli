"""Public manager lifecycle behavior before shared finalizer extraction."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from agentcli.agent.tasks import BackgroundTask, TaskManager
from agentcli.policy import RunPolicy


def command(code: str) -> str:
    return f'"{sys.executable}" -u -c "{code}"'


async def joined(task: BackgroundTask) -> None:
    assert task._reader_task is not None
    await asyncio.wait_for(asyncio.shield(task._reader_task), 10)


async def ready(task: BackgroundTask) -> None:
    async with asyncio.timeout(10):
        while "ready" not in task.output_lines:
            assert task.status == "running"
            await asyncio.sleep(0.01)


@pytest.fixture(params=["0", "1", None], autouse=True)
def lifecycle_flag(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.param is None:
        monkeypatch.delenv("AGENTCLI_INVOCATION_LIFECYCLE", raising=False)
    else:
        monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", str(request.param))


@pytest.mark.asyncio
@pytest.mark.parametrize("code,status", [(0, "completed"), (7, "failed")])
async def test_natural_exit_retains_results_and_manager_reuse(
    tmp_path: Path, code: int, status: str
) -> None:
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    try:
        task = await manager.start_task(command(f"print('retained'); exit({code})"))
        await joined(task)
        assert task.status == status and task.returncode == code
        assert task.end_time is not None and task.end_time >= task.start_time
        assert manager.get_task(task.id) is task
        assert manager.get_logs(task.id)["lines"] == ["retained"]
        end = task.end_time
        assert (await manager.kill_task(task.id))["success"]
        assert task.end_time == end and task.status == status
        second = await manager.start_task(command("print('second')"))
        await joined(second)
        assert second.status == "completed" and second.returncode == 0
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["kill", "overlap", "timeout"])
async def test_stop_retains_terminal_record(tmp_path: Path, mode: str) -> None:
    manager = TaskManager(
        policy=RunPolicy(
            root=tmp_path, allow_execution=True, timeout_seconds=2 if mode == "timeout" else 10
        )
    )
    try:
        task = await manager.start_task(command("print('ready'); input()"))
        await ready(task)
        if mode == "timeout":
            await joined(task)
            assert task.status == "timed_out"
        elif mode == "overlap":
            await asyncio.wait_for(
                asyncio.gather(manager.kill_task(task.id), manager.cleanup_all()), 10
            )
            assert task.status == "killed"
        else:
            assert (await manager.kill_task(task.id))["success"]
            assert (await manager.kill_task(task.id))["success"]
            assert task.status == "killed"
        assert task.process is not None and task.process.returncode is not None
        assert task.returncode == task.process.returncode
        assert task.end_time is not None
        assert manager.get_task(task.id) is task
        assert "ready" in manager.get_logs(task.id)["lines"]
    finally:
        await manager.cleanup_all()


@pytest.mark.asyncio
async def test_reader_cancelled_before_entry_requires_shutdown_rescue(
    tmp_path: Path,
) -> None:
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    task: BackgroundTask | None = None
    try:
        # start_task schedules the reader immediately before returning without another await.
        task = await manager.start_task(command("input()"))
        assert (await manager.kill_task(task.id))["success"]
        from agentcli.agent._invocation import invocation_lifecycle_enabled

        if invocation_lifecycle_enabled():
            assert task._reader_task is not None and task._reader_task.done()
            assert task.status == "killed"
            assert task.process is not None and task.process.returncode is not None
            assert task.end_time is not None and task.returncode is not None
        else:
            assert task._reader_task is not None and task._reader_task.cancelled()
            assert task.status == "killed"
            assert task.process is not None and task.process.returncode is None
            assert task.end_time is None and task.returncode is None
    finally:
        await asyncio.wait_for(manager.cleanup_all(), 10)
        if task is not None:
            assert task.process is not None and task.process.returncode is not None
            assert task.end_time is not None


@pytest.mark.asyncio
async def test_invocation_lifecycle_default_enabled_and_zero_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agentcli.agent._invocation import invocation_lifecycle_enabled

    monkeypatch.delenv("AGENTCLI_INVOCATION_LIFECYCLE", raising=False)
    assert invocation_lifecycle_enabled() is True
    manager = TaskManager(policy=RunPolicy(root=tmp_path, allow_execution=True))
    try:
        default_task = await manager.start_task(command("print('ready', flush=True); input()"))
        assert id(default_task) in manager._finalizers

        monkeypatch.setenv("AGENTCLI_INVOCATION_LIFECYCLE", "0")
        assert invocation_lifecycle_enabled() is False
        legacy_task = await manager.start_task(command("print('ready', flush=True); input()"))
        assert id(legacy_task) not in manager._finalizers
    finally:
        await manager.cleanup_all()
