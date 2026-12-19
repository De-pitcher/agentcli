"""Reject a test interpreter whose isolated I/O worker loads another checkout."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path


def check_environment(root: Path, executable: str) -> None:
    """Check normal and isolated imports without changing Python's search path."""
    expected = [
        (root / "agentcli" / "__init__.py").resolve(),
        (root / "agentcli" / "_io_worker.py").resolve(),
    ]
    probe = (
        "import json, agentcli, agentcli._io_worker; "
        "print(json.dumps([agentcli.__file__, agentcli._io_worker.__file__]))"
    )
    for label, flags in (("normal", []), ("isolated", ["-I"])):
        try:
            result = subprocess.run(
                [executable, *flags, "-c", probe],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"{label} import probe timed out") from None
        except OSError:
            raise RuntimeError(f"{label} import probe failed to start") from None
        if result.returncode != 0:
            raise RuntimeError(f"{label} import probe failed")
        try:
            origins = json.loads(result.stdout)
            if (
                not isinstance(origins, list)
                or len(origins) != len(expected)
                or not all(isinstance(origin, str) for origin in origins)
            ):
                raise ValueError
            actual = [Path(origin).resolve() for origin in origins]
        except (ValueError, OSError):
            raise RuntimeError(f"{label} returned an invalid import probe") from None
        if actual != expected:
            raise RuntimeError(
                f"{label} imports a different checkout; create a dedicated virtual environment "
                "and install this checkout with python -m pip install -e ."
            )


def main() -> int:
    """Validate the interpreter used to launch this script."""
    try:
        check_environment(Path(__file__).resolve().parents[1], sys.executable)
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        return 1
    print("Normal and isolated imports match this checkout.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
