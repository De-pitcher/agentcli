"""Checks that the test preflight catches isolated workers from another checkout."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts.check_test_environment import check_environment


def _origins(root: Path) -> str:
    return json.dumps(
        [
            str(root / "agentcli" / "__init__.py"),
            str(root / "agentcli" / "_io_worker.py"),
        ]
    )


def test_matching_parent_and_isolated_worker(tmp_path):
    result = subprocess.CompletedProcess([], 0, _origins(tmp_path), "")
    with patch("scripts.check_test_environment.subprocess.run", return_value=result) as run:
        check_environment(tmp_path, "python")
    assert run.call_count == 2
    assert run.call_args_list[0].args[0][:2] == ["python", "-c"]
    assert run.call_args_list[1].args[0][:3] == ["python", "-I", "-c"]
    assert all(call.kwargs["timeout"] == 30 for call in run.call_args_list)


def test_isolated_worker_from_another_checkout_is_rejected(tmp_path):
    results = [
        subprocess.CompletedProcess([], 0, _origins(tmp_path), ""),
        subprocess.CompletedProcess([], 0, _origins(tmp_path / "other"), ""),
    ]
    with (
        patch("scripts.check_test_environment.subprocess.run", side_effect=results),
        pytest.raises(RuntimeError, match="isolated.*different checkout"),
    ):
        check_environment(tmp_path, "python")


@pytest.mark.parametrize("output", ["", "not JSON", "{}", '["one"]'])
def test_invalid_probe_output_is_rejected(tmp_path, output):
    result = subprocess.CompletedProcess([], 0, output, "")
    with (
        patch("scripts.check_test_environment.subprocess.run", return_value=result),
        pytest.raises(RuntimeError, match="invalid import probe"),
    ):
        check_environment(tmp_path, "python")


def test_probe_errors_are_sanitized(tmp_path):
    result = subprocess.CompletedProcess([], 1, "", "private child output")
    with (
        patch("scripts.check_test_environment.subprocess.run", return_value=result),
        pytest.raises(RuntimeError, match="probe failed") as error,
    ):
        check_environment(tmp_path, "python")
    assert "private child output" not in str(error.value)


def test_probe_timeout_is_bounded(tmp_path):
    with (
        patch(
            "scripts.check_test_environment.subprocess.run",
            side_effect=subprocess.TimeoutExpired("python", 30),
        ),
        pytest.raises(RuntimeError, match="probe timed out"),
    ):
        check_environment(tmp_path, "python")
