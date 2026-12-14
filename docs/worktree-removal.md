# Managed worktree removal and recovery

`WorktreeManager.remove_worktree(branch_or_id, force=True, delete_branch=False)` returns
`True` only when Git removed the verified worktree and all requested branch and catalog
cleanup completed. A refusal, an uncertain result, or partial cleanup returns `False`.
The command interfaces retain their existing boolean success and failure handling.
Review the manager warning for which steps completed before attempting recovery.

Removal verifies one unambiguous catalog identity against Git's NUL-delimited worktree
list and its exact branch. Git's listing is captured as bytes and decoded with Python's
filesystem decoder, which uses UTF-8 on Windows and preserves filesystem bytes on POSIX.
This avoids locale-dependent decoding and universal newline conversion in paths. Other
Git operations retain their existing text mode. ID matching retains the legacy `lower()`
comparison, including its Unicode behavior.
The target must be a direct child of the configured managed
directory. Relative custom directories and absolute custom directories remain supported.
The primary checkout, detached or locked worktrees, static links/junctions and ambiguous
or malformed catalog claims are retained. `force=True` does not bypass these checks.

Git is the only mechanism that removes the target directory. A nonzero Git exit never
triggers recursive filesystem cleanup or a global worktree prune. An exit of zero with
a residual directory also retains the catalog and reports failure. Requested branch
deletion still uses `-d` for nonforced removal and `-D` for forced removal, after checking
that the branch still points at the observed worktree commit.

## Recovering an incomplete request

1. Stop automatic retries and retain the selected directory, catalog and Git state.
   Inspect `git worktree list --porcelain`, the directory and the catalog entry before
   choosing a recovery operation. The catalog is `.worktrees.json` inside the configured
   managed directory. Manager listing hides entries whose directory is already absent,
   so inspect the catalog itself when the warning reports partial completion.
2. If Git returned failure or the target remains, preserve local changes and resolve the
   reported Git condition manually. Do not delete the directory or catalog merely to
   make the error disappear. No automatic unlock or pruning occurs during removal.
3. If the worktree was removed but branch cleanup failed, the catalog entry remains.
   A nonzero exit or timeout after branch deletion was dispatched leaves its outcome
   unconfirmed. Inspect Git's branch refs before any deliberate merge or deletion.
   The warning distinguishes an unattempted deletion from an unconfirmed outcome.
   A repeated
   manager call cannot recover a missing target and will retain the entry.
4. If catalog cleanup failed after removal, the warning states whether requested branch
   deletion also completed. Preserve and review the catalog entry against the current
   Git state. Correct only the verified obsolete entry after addressing its write or
   conflict condition, retaining unrelated and unknown fields.

The catalog must be a regular file before every read and comparison. Static FIFOs,
devices, sockets, directories and redirected catalog paths are rejected without opening
them. No arbitrary new catalog size limit is imposed. The existing file-read and memory
limits govern separate components and do not define a worktree catalog format limit.

Catalog cleanup writes a separate file in the same managed directory, flushes it and
uses atomic replacement. A write failure retains the original catalog. Detected catalog
changes stop cleanup. No recovery journal or automatic recovery is introduced. Interrupted
processes may leave a `.worktrees-*.tmp` file; retain it for inspection rather than treating
its presence as permission to remove any worktree.

## Scope and limits

This change covers the legacy manager removal used by the direct CLI and TUI discard
commands. Governed tool factory reconstruction, effective force authorization, creation,
explicit pruning, merging and the watcher lifecycle need separate acceptance. In
particular, the preexisting creation path can remove an existing directory and is outside
this fix. Historical Issue 77 records and work remain separate.

Path and branch checks detect static mismatches. They do not provide an operating-system
sandbox or prevent hostile replacement between checks and Git execution. Concurrent
catalog writers can race between the last comparison and atomic replacement. Use one
operator at a time, including external Git commands that change refs or worktrees and
external catalog writers. Each Git request in removal has a 30-second deadline. After
a removal request has been dispatched, a timeout or nonzero exit does not establish that
Git made no changes. The retained catalog describes the attempted target; inspect the
directory, live worktree list and branch refs before retrying. These pre-open checks do
not prevent a hostile special-file replacement between the check and the actual open.
