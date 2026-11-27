# Workspaces

Workspaces owns workspace visibility, ordering, archive preferences, and directory browsing. It provides `WORKSPACES`, `WORKSPACE_EVENTS` and `WORKSPACE_DIRECTORIES`. Startup registers the configured root. Session owns the directory and publishes membership changes through a persistent ordered index. Workspaces applies changes on catalog reads and local session events, committing members, counts, and its revision in one transaction. Removing a workspace from the list preserves session membership. Registering the same path makes the workspace visible again with its existing session order.

Workspace lists, member lists, and archive lists support cursor pagination. A new read incorporates changes written by a different runtime process. Local workspace resource, ordering and archive events are available through SSE. Replay frames, sequence and subscribers live in the serving process. The replay window defaults to 512 frames and 8 MiB. Subscribers hold a cursor and a coalesced wakeup. An expired cursor requires a fresh snapshot. The snapshot's SSE cursor is recorded before reading its data.

```python
from XBotv2.workspaces.api.contracts import WORKSPACES

workspaces = ctx.require(WORKSPACES)
listing = await workspaces.list()
```
