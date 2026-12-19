# Running the non-live baseline

Use a separate virtual environment for each checkout or Git worktree. The I/O
helper runs with Python's `-I` flag and loads the installed package independently
of the test runner's working directory. Sharing an editable environment between
worktrees can combine two revisions and produce misleading process, MCP and
workspace failures. Setting `PYTHONPATH` does not fix isolated imports.

From the intended checkout, create an environment and install that checkout.
These PowerShell commands work on Windows without changing user-wide settings.

```powershell
& {
    $ErrorActionPreference = 'Stop'
    $env:PYTHONIOENCODING = 'utf-8'
    Remove-Item Env:OPENROUTER_API_KEY -ErrorAction SilentlyContinue

    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Virtual environment creation failed.' }
    .\.venv\Scripts\python.exe -m pip install -e ".[dev]"
    if ($LASTEXITCODE -ne 0) { throw 'Dependency installation failed.' }
    .\.venv\Scripts\python.exe -m pip check
    if ($LASTEXITCODE -ne 0) { throw 'Dependency validation failed.' }
    .\.venv\Scripts\python.exe scripts/check_test_environment.py
    if ($LASTEXITCODE -ne 0) { throw 'Checkout import preflight failed.' }
    .\.venv\Scripts\python.exe -m pytest -m 'not live' --basetemp=.pytest-temp
    if ($LASTEXITCODE -ne 0) { throw 'Non-live baseline failed.' }
}
```

Paste the entire block to preserve its stop-on-failure behavior in an interactive
PowerShell session. Run commands sequentially. The preflight checks both normal
and isolated imports
against this checkout and fails before testing if they differ. It does not change
import paths or package installation. Recreate the environment after moving a
checkout. On other platforms use `.venv/bin/python` for the same commands.

The full non-live selection includes integration tests that launch real local
subprocesses and MCP servers. It requires permission to create and terminate child
processes and writable temporary storage. It uses the coverage threshold in
`pyproject.toml`. The CI coverage job's `not integration and not live` selection is
narrower and is not a substitute for this baseline. No new capability skips are
introduced by this setup.

The two semantic-search tests that exercise the default vector store use a
per-test `tmp_path` database through `AGENTCLI_VECTOR_DB`. This keeps their shared,
file-backed SQLite behavior while avoiding the user's cache directory and state
left by other tests. Explicit database-path tests and production defaults remain
unchanged. Do not use `:memory:` for the semantic-reference test, which opens the
same database through separate store instances.

For restricted hosts, an environment may be created in another writable location.
Use that environment's Python for installation, preflight and pytest. Keep test
temporary files in a writable checkout directory with `--basetemp`. This option
relocates pytest's own temporary paths. Tests using Python's `tempfile` module can
still use the session's `TEMP` or `TMP` directory. On restricted Windows hosts,
create a short, writable temporary directory and set both `$env:TEMP` and
`$env:TMP` to its absolute path in the current PowerShell session before running
the block. Restore their previous values afterward. Avoid persistent user-wide
environment changes. Never point tests at customer data, provider credentials,
or a persistent personal vector store.
