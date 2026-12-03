# Persistence

## Plugin contract

### Loading and configuration

Tree `persistence` has a process facet in the Agent, server and ACP profiles.
It requires `runtime_paths`, opens the configured data root once for that
process scope, and registers `PERSISTENCE` and `ORDERED_LOG`.

### Public surfaces and ownership

`api/contracts.py` exposes `Store.bind(owner, *models)`.
`api/orm.py` defines the Peewee base model, `Models.at(scope, lease)` and
scoped `read` and `write` callbacks. AgentLoop obtains an `OrderedLog`
for each rollout path through `ORDERED_LOG`. AgentLoop owns the event records
and index schema. Persistence implements file I/O, append and bounded reads.
Before runtime startup, the native CLI opens a temporary read-only store to
look up a saved session's workspace.

### Events and failure behavior

The store runs a synchronous transaction callback and commits or rolls back before `Repository.write` returns. Owners publish their own events after commit. An append with uncertain durability is reported as such so owners can reconcile the canonical log.

### Model context and cache

The store is model-agnostic. Reading, writing, backup and paging contribute no prompt or Tool schema. AgentLoop and feature owners decide what retrieved data enters a request.

### State and lifecycle

SQLite stores owner-scoped rows and indexed cursors. Scope writes use the session lease. JSONL indexed paging is bounded by the committed prefix. The process closes the store after dependent scopes release leases.

Owners declare their fields, indexes and query expressions with Peewee.
The store checks that a binding agrees with the applied schema. Built-in
schema changes run in the release migration before plugin mounting.
Third-party owners manage their own migrations.

### Verification

In `persistence/tests/test_storage.py`, exercise rollback, cursor paging, owner isolation, reopen, and a retry against an exact JSONL prefix. Use the public interfaces from an application.

See [storage design and API](../../docs/persistence.md) for transaction, log and migration boundaries.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

The process owns the SQLite store under its runtime data directory. Use
`xbot serve --data-dir /path/to/data` to select that directory. All clients that
should see the same sessions must connect to the server using that directory.

```yaml
plugins:
- id: persistence
  disabled: false
```
