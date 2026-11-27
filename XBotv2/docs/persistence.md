# Persistence and storage

The [storage and recovery reference](../.agents/skills/xbot-plugin-development/references/session-trace.md)
define owner schemas, scopes, transactions, pagination and write leases.
The public types and store factory live in
[persistence.api.contracts](../persistence/api/contracts.py).

The Python backend uses `<data-root>/storage/state.sqlite3` in WAL mode.
Each thread's `sessions/<id>/threads/<id>/rollout.jsonl` is the source of
committed conversation facts. The SQLite history, inbox and execution tables
are projections with a byte checkpoint per thread. See the
[rollout contract](../../SESSION_ROLLOUT.md).
Session and thread writes use an exclusive session lease. Each plugin binds
its schema, then opens a handle at global, session or thread scope. Plugins
declare queries and indexes for their own models. Opening a blank thread
keeps it in memory until it has state to persist.

Database initialization is serialized by a local file lock. The initialized
database and new session-owned objects are published from staged files.
Artifact forks can use hard links or stream a copy in bounded chunks. For a
user-selected backup or export path, exclusive creation preserves any existing
file. On a filesystem without hard links, a new export can be visible during
its copy. Use the file after the command completes.

Session owns identity, the session directory, and fork coordination.
AgentLoop owns message bodies, transcripts, working sets, inbox and
execution records. Long tool output and media can live in immutable
session-level objects. AgentLoop resolves their references through the
active thread's artifact store. Todo, Usage, Permissions, Goal, Jobs, Team
and Workspaces bind their own schemas. During fork, each owner copies its
data before Session publishes the new entry.

Transcript pages seek by persistent position with a row and byte budget.
Compaction replaces the model working set while preserving the transcript.
Reopening a thread catches up its unprojected log suffix and loads the current
working set. Workspace membership follows
the session directory's durable revision cursor. Artifact bodies and saved
Shell output support range reads.

`xbot session export/import` and the TUI's `/export` and `/import` use the
same conversation archive. The package preserves a fixed JSONL prefix and the
objects it references. Imports publish a new session after replay and validation.
