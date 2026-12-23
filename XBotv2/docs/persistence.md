# Persistence and storage

The Python backend uses `<data-root>/storage/state.sqlite3` in WAL mode.
Session owns session and thread identities and coordinates forks. AgentLoop
owns conversation facts. Each thread's
`sessions/<session>/threads/<thread>/rollout.jsonl` stores the committed
events and message bodies. SQLite holds AgentLoop's positions, statuses and
query indexes. Each other plugin owns its durable state.

## Declaring plugin data

Define a Peewee model that extends
[`Record`](../persistence/api/orm.py). Give its table a
`data:<owner>:<name>` name and declare its global, session or thread scope.
Put `scope` first in the primary key and in indexes that serve scoped
queries. Use normal columns for values filtered, joined or ordered by a query.
Use `DocumentField(Type)` for a bounded document read and written as one
value. The field validates the Python type and encodes it as SQLite text.

Bind the models once in a process facet with
`ctx.require(PERSISTENCE).bind(owner, *models)`. Open a repository with
`models.at(scope, lease)`. Use `read` and `write` with synchronous callbacks
and schedule them through `run_file_io` from async code. Query via
`tx.relation(Model)` and Peewee expressions. Pass a stable unique order and
`PageRequest(rows, bytes, after)` to `tx.page`. Use `tx.scan` to consume
successive pages inside the same transaction. A global query over
session or thread rows requires an explicit `catalog=(Model, ...)` binding.
See the [working plugin example](../.agents/skills/xbot-plugin-development/assets/release-note/src/xbot_release_note/plugin.py).

Session and thread writes require the existing session lease. Each owner
with scoped data handles `COPY_SESSION` and records completion once it has
copied or deliberately reset its state. `copy_models` copies rows in bounded
pages. Built-in schema changes belong to the release migration. Third-party
owners manage their own migrations.

## Conversation reads and archives

Transcript pages seek by persistent position. The working set has its own
order and points at the same bodies. Compact replaces ranges in the working
set and keeps the transcript available. A normal reopen reads the current
working set and projects the Rollout suffix after the last SQLite
checkpoint. See the [rollout contract](../../SESSION_ROLLOUT.md).

`xbot session export/import` and the TUI's `/export` and `/import` use the
same archive. An export packages a fixed JSONL prefix and the immutable
objects it references. An import replays the package and then publishes
the staged session. Artifacts and saved shell output support byte-range
reads through the owner's API.

Tool display records expose bounded previews for command and patch arguments.
The display body endpoint accepts `argument:<name>` to page a string argument
with its original line breaks and whitespace.

Startup upgrades older data roots to SQLite format 5. See [release migrations](releases.md) for backup and recovery.
