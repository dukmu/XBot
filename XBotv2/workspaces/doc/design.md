# Workspaces

## Plugin contract

### Loading and configuration

Tree `workspaces` mounts a process facet in server and ACP profiles. Its replay settings are separate from the Agent thread event stream.

### Public surfaces and ownership

`WORKSPACES`, `WORKSPACE_EVENTS` and `WORKSPACE_DIRECTORIES` expose ordered workspace/member lists, directory browsing and carrier subscriptions.

### Events and failure behavior

Subscribes to `SESSION_RESOURCE_CHANGED` and `SESSION_RESOURCE_REMOVED`. Publishes typed workspace resource and order events. A stale replay cursor requires fetching an updated snapshot.

### Model context and cache

Directory catalog and ordering are client data. Opening a different workspace through Session can indirectly change paths and instructions in a new request. Catalog reads do not contribute prompt text.

### State and lifecycle

The owner stores workspace preferences, membership projection and index revision transactionally. The process bounds replay frames and subscriber wakeups. Removing visibility preserves session membership.

### Verification

Use `tests/core/test_workspaces.py` for paging, independent root writes and restored preferences.

Workspaces owns workspace visibility, ordering, archive preferences, and directory browsing. It provides `WORKSPACES`, `WORKSPACE_EVENTS` and `WORKSPACE_DIRECTORIES`. Startup registers the configured root. Session owns the directory and publishes membership changes through a persistent ordered index. Workspaces applies changes on catalog reads and local session events, committing members, counts, and its revision in one transaction. Removing a workspace from the list preserves session membership. Registering the same path makes the workspace visible again with its existing session order.

Workspace lists, member lists, and archive lists support cursor pagination. A new read incorporates changes written by a different runtime process. Local workspace resource, ordering and archive events are available through SSE. Replay frames, sequence and subscribers live in the serving process. The replay window defaults to 512 frames and 8 MiB. Subscribers hold a cursor and a coalesced wakeup. An expired cursor requires a fresh snapshot. The snapshot's SSE cursor is recorded before reading its data.

```python
from XBotv2.workspaces.api.contracts import WORKSPACES

workspaces = ctx.require(WORKSPACES)
listing = await workspaces.list()
```

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Manage registered workspaces through the workspace catalog. This plugin
exposes no YAML config keys. A session's directory can be changed with the
TUI's `/cd`; it belongs to that saved session.

```yaml
plugins:
- id: workspaces
  disabled: false
```
