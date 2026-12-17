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
        context=RunContext(policy=RunPolicy(root=tmp_path, allow_execution=True))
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
