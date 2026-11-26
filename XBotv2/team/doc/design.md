# Team

The `teams` plugin owns team membership and message boards within a session. It is loaded by the standard configuration and can be disabled with `disabled: true` on its plugin entry. Agents discover the `team` tool through the `subagents` group. The tool uses the normal permission flow.

| Action | Behavior |
| --- | --- |
| `create` | Create a named team and optionally add existing threads. The creator becomes the manager and a member. |
| `list` | List teams that include the calling thread. |
| `update` | Rename a team or replace its membership. Only the manager can update it. |
| `dissolve` | Remove the group and its messages. Member threads keep running independently. |
| `publish` | Save a message for the team and optionally notify members. |
| `read` | Count messages, read the latest messages, look up IDs, or continue after a message ID. |

Updates and dissolution accept `expected_revision` to protect concurrent edits. Reads return `total`, `messages`, `missing_ids`, and a cursor for sequential reads. The tool defaults to the latest 10 messages. `ids` returns results in request order. For `after`, an empty cursor starts at the beginning and an omitted `count` reads all remaining messages.

Publishing commits the message before attempting delivery. `notify` accepts `none`, `mentions`, or `all`. `delivery` accepts `steer` or `queue` and uses the existing thread inbox. The result records acceptance or failure for each recipient. Acceptance means the input entered the inbox. A caller can retry the same request with the same `operation_id` to reuse the saved message and retry delivery. Notifications have a stable input identity per message and recipient. Changing the request under the same ID returns `operation_conflict`. The tool derives this ID from the calling thread and the tool invocation.

The `teams` capability version 1 publishes `teams.manage`, `teams.list`, `teams.publish`, and `teams.read` through `/operations`. `teams.list` takes the thread scope directly. The other requests carry it in `actor`. The HTTP read selection accepts `{"total":true}`, `{"latest":5}`, `{"ids":["message-id"]}`, or `{"after":"message-id","count":5}`. Error bodies carry `status`, `code`, and `message`, with the same status on the HTTP response.

Native sessions persist the board and operation receipts in the plugin's session SQL tables. A native session fork copies the board and starts fresh operation receipts. Shared sessions with `team-boards` persist membership changes, board posts, and operation receipts in atomic `teams.changed` records under the existing session writer lease. Either runtime rebuilds the same board from those records and uses the common input checkpoints to recognize previously accepted notifications.
