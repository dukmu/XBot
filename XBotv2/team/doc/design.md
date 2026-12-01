# Team

## Plugin contract

### Loading and configuration

Tree ID `teams` loads `team` in Agent/server profiles and is optional. It binds a process data domain, session `TEAM` service and child-compatible thread tools.

### Public surfaces and ownership

`TEAM` owns team records and collaboration message operations. `teams.manage`, `teams.list`, `teams.publish` and `teams.read` are the versioned server capability.

### Events and failure behavior

The publish operation commits a message and uses recipient-specific input IDs for retryable delivery. Reusing an ID with different content returns `operation_conflict`. `COPY_SESSION` handles the owner's fork policy.

### Model context and cache

A recipient can receive an attributed inbox notification. The team board is looked up by bounded read rather than rendered into every system message. Disabling team removes its Tool registration and subsequent contributions.

### State and lifecycle

Team state and messages are session-owned. Revision checks and indexed recipient/position reads bound updates and pagination. Live participant thread state stays with Session.

### Verification

Use `team/tests/test_team.py` for repeated operation IDs, authorization and paged reads. Compare exact runtime input IDs on retried publication.

The `teams` plugin owns team membership and message boards within a session. It is loaded by the standard configuration and can be disabled with `disabled: true` on its plugin entry. Agents discover the `team` tool through the `subagents` group. The tool uses the normal permission flow.

| Action | Behavior |
| --- | --- |
| `create` | Create a named team and optionally add existing threads. The creator becomes the manager and a member. |
| `list` | List teams that include the calling thread. |
| `update` | Rename a team or replace its membership. Only the manager can update it. |
| `dissolve` | Remove the group and its messages. Member threads keep running independently. |
| `publish` | Save a message for the team and optionally notify members. |
| `read` | Count messages, read the latest messages, look up IDs, or continue after a message ID. |

Updates and dissolution accept `expected_revision` to protect concurrent edits. Reads return `total`, `messages`, `missing_ids`, and a cursor for sequential reads. The tool defaults to the latest 10 messages. `ids` returns results in request order. For `after`, an empty cursor starts at the beginning and an omitted `count` requests up to 100 messages. A request can select at most 400 messages at once.

Publishing commits the message before attempting delivery. `notify` accepts `none`, `mentions`, or `all`. `delivery` accepts `steer` or `queue` and uses the existing thread inbox. The result records acceptance or failure for each recipient. Acceptance means the input entered the inbox. A caller can retry the same request with the same `operation_id` to reuse the saved message and retry delivery. Notifications have a stable input identity per message and recipient. Changing the request under the same ID returns `operation_conflict`. The tool derives this ID from the calling thread and the tool invocation.

The `teams` capability version 1 publishes `teams.manage`, `teams.list`, `teams.publish`, and `teams.read` through `/operations`. `teams.list` takes the thread scope directly. The other requests carry it in `actor`. The HTTP read selection accepts `{"total":true}`, `{"latest":5}`, `{"ids":["message-id"]}`, or `{"after":"message-id","count":5}`. Error bodies carry `status`, `code`, and `message`, with the same status on the HTTP response.

The plugin persists membership, board messages, and operation receipts in its own Session-scoped ORM models. A fork copies the board and starts fresh operation receipts. Notifications use the AgentLoop's durable input ID to recognize earlier delivery.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Create and manage teams through its tools. This plugin exposes no config
keys. The declaration ID is `teams` and the module name is `team`.

```yaml
plugins:
- id: teams
  disabled: false
```
