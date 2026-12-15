# Governed worktree inventory

The native and MCP tool named `worktree` supports read-only inventory. Use `{}` or
`{"action": "list"}`. Established action casing is normalized, so `LIST` is accepted.
The result remains `{"worktrees": [...], "total": N}` with the existing metadata fields.
The count describes the returned entries. There are no branch filters or mutation flags.

Governed calls reject every other action and alias, including create, add, new, status,
info, diff, merge, apply, discard, remove, delete and prune. Unknown or conflicting
selectors, branch/name filters, force and delete-branch flags are rejected, including
flags set to false. Elevated write, execution and discard permissions do not enable
these actions. The existing read-only mutation diagnostic is preserved where applicable.
`workspace.git_worktree` is denied at authorization as well as being absent from its
discovery schema. Use the separate `worktree` inventory tool.

This is an intentionally narrower governed contract. Previously the registered worktree
factory failed at construction while discovery advertised mutation commands. Direct
policy-bound agents could also reach legacy methods. The new contract enables inventory
and explicitly closes those governed mutation paths. Direct human CLI/TUI branch commands
and unmanaged legacy manager methods retain their separate behavior. Watcher operations
and Issue 77 are outside this change.

## Acquisition and scope

Inventory reads only `.agentcli/worktrees/.worktrees.json` under the captured policy
workspace. Absent storage yields an empty inventory and creates no directory. Custom
legacy manager locations cannot be selected through this tool. Existing metadata fields
retain their catalog meaning, including snapshot commit and catalog status. Inventory
does not certify a worktree's cleanliness or whether a later mutation is safe.

The fixed catalog read runs in the owned I/O helper. It rejects static links, junctions,
nonregular files, malformed JSON, duplicate or conflicting identities and paths outside
the managed directory. Reads use the existing `max_file_bytes` acquisition limit, with
nonblocking/no-follow opening where the host supports it and a descriptor regular-file
check before reading. Unknown metadata fields are not returned. Invalid input reports a
bounded failure rather than exposing catalog contents or paths in an exception.
Catalog path strings are untrusted. A pure lexical check requires an absolute direct
child of the fixed managed directory before any filesystem inspection of that string.
Traversal spellings, network/device namespaces and alternate Windows file names are
rejected first. The existing containment, link and directory checks still run afterward.

Only existing managed directories whose exact paths and branch refs appear in a complete
Git worktree listing are returned. Stale catalog entries and detached or prunable
registrations are omitted without catalog writes. Ambiguous live paths or branches cause
failure. Uncataloged Git checkouts, including the primary checkout, are never returned.

The only Git requests are `git rev-parse --show-prefix` and
`git worktree list --porcelain -z`. The first verifies the authorized workspace is a Git
root before requesting its inventory. The owned asynchronous process implementation
supplies the policy environment, deadline, bounded output and process-tree cleanup.
It does not inherit provider keys or Git environment overrides. Git's listing is decoded
without newline translation using the filesystem decoder. Truncated or invalid output
and oversized results fail without returning a partial inventory.

Git selection also runs in a fixed owned helper. It searches only absolute, normalized local host
PATH directories outside the workspace, rejects resolved directories and executables
that point into the workspace, and returns a resolved absolute executable path. Empty,
relative, network/device and workspace search paths cannot select a program from the
working directory. Windows requires a native `git.exe`; POSIX requires an executable
regular `git` file. The two requests execute that absolute path directly. If no suitable
installation is available, inventory fails without dispatching Git. The host's executable
installation and PATH remain trusted configuration. This lookup does not establish binary
authenticity or prevent replacement by a hostile writer after resolution.

The policy deadline bounds the entire governed operation. Cancellation propagates to
the owned helper or Git process and waits for cleanup. A trusted Git installation and
working owned-process support are prerequisites. Static path checks and a catalog/Git
snapshot do not prevent hostile concurrent directory replacement or provide an operating
system sandbox. Run one cooperating worktree operation at a time. Linux process-group,
external MCP host and packaged-artifact acceptance require their own verification.
