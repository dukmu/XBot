# HTTP and SSE API

This page records resource routes and their transport contracts. The
running server's OpenAPI schema publishes request and response models.
The handbook's [client guide](../.agents/skills/xbot-plugin-development/references/client-runtime.md)
describes client behavior, and its [API map](../.agents/skills/xbot-plugin-development/references/xbot-api.md)
points to owner declarations.

The server is FastAPI with typed Pydantic wire models. The route owner is the
plugin's `api/protocol.py`; `impl/plugin.py` contributes the router when the
server carrier and required services exist. `GET /hello` is not used: the
protocol handshake is `POST /hello`.

## Core

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/health` | `health` | `HealthResponse` |
| POST | `/hello` | `hello` | `HelloResponse`; rejects unsupported protocol versions with 426 |
| GET | `/operations` | Discover operations | Owner catalog |
| POST | `/operations` | Invoke an operation | Owner result |

For a client that can connect to either runtime, send
`{"protocol_version":"xbot.v4"}` to `POST /hello`. The reply includes the
selected version and runtime name. An omitted or blank thread selects `main`.
Both session opening routes return HTTP 409 with retryable code `busy` if a
different process holds the session writer lease. Reuse the owning server or
let it close the session before resuming elsewhere.
Existing Python clients can continue to use `xbotv2.v3` and the resource routes
below. The operation catalog reflects the plugins available in this process.

Send `{"operation":"configuration.read","request":{"id":"config:overlay","scope":"global"}}`
to read the plugin YAML. `configuration.list` accepts a thread selector, or `{}`
for the global and launch workspace overlays. With a `thread` containing
`session_id` and `thread_id`, `configuration.read` uses the workspace of that
thread. The session scope requires the same thread selector. An omitted selector
for the workspace scope uses the server's launch workspace. `configuration.validate` and `configuration.apply`
accept `key`, the revision from the read result, and the proposed YAML `content`.
Validation checks YAML and the plugin declaration format, leaving the file
untouched. Apply checks the document revision and writes the original text.
Both return `document` or `error`. A stale draft returns `revision_conflict`.
Invalid YAML returns `invalid_document` with a line and column when available.
Runtime plugins interpret their own settings when the saved overlay loads.
Overlay operations can resolve a stored thread before it attaches. This lets a
TUI repair settings when model selection prevents the thread from opening.
When thread creation encounters malformed overlay YAML, it returns HTTP 400
with `invalid_overlay_yaml`, the source path, and the YAML position when available.

`configuration.outline` accepts a YAML draft in `content` and returns an ordered
list of node labels, nesting depths, and zero-based line and character positions.
It reads the supplied draft and leaves the saved revision untouched. A large
outline can return a partial list with `truncated` set to true.
An editable single-line value includes a `scalar` range with UTF-8 byte offsets
`start` and `end`. `configuration.edit_value` accepts the same draft as
`content`, the zero-based node `index`, and a new YAML literal as `value`.
It returns an updated draft or an error. Save the result through
`configuration.apply` with the original revision.

`configuration.edit_list` accepts the draft as `content`, the zero-based node
`index`, and an `operation` of `add`, `remove`, `move_up`, or `move_down`.
Pass one single-line YAML `value` for `add`. An add on a list appends to it,
and an add on an item inserts after that item. Other operations apply to items.
Use the returned draft with `configuration.apply` to save it.

`configuration.edit_mapping` accepts `content`, node `index`, and `operation`.
Pass one single-line `key: value` entry as `value` for `add` or `add_sibling`.
`add` uses the selected mapping when available, or the mapping containing the
selected key. `add_sibling` always uses the containing mapping. `remove` deletes
the selected key and its value. The reply contains the edited draft or an error.

## Sessions and threads

The common operation catalog exposes `session.scope.open`,
`session.scope.inspect`, and `session.scope.activate`. Pass the `session_id`
and `thread_id` as explicit selectors when referring to an existing scope.
Open accepts `mode` (`new`, `reuse`, or `resume`) and an optional
`workspace_root`. It returns a `scope` with the selected `key`, `workspace_root`,
`status`, `kind`, and `activated` state. Activate persists a live scope so it can
be explicitly resumed. Display titles are supplied by the runtime, with
`title_source` included when known. Use the resource routes below for the
existing Python clients.

| Method | Path | Operation | Result |
|---|---|---|---|
| POST | `/sessions` | `open_session` | `OpenSessionResponse` |
| GET | `/sessions` | `list_sessions` | `SessionListResponse` and catalog cursor |
| GET | `/sessions/{session_id}` | `get_session` | `SessionSummary` |
| PATCH | `/sessions/{session_id}` | `rename_session` | `SessionSummary` |
| POST | `/sessions/{session_id}/fork` | `fork_session` | `ForkResponse` |
| DELETE | `/sessions/{session_id}` | `delete_session` | `DeleteSessionResponse` |
| GET | `/sessions/{session_id}/threads` | `list_threads` | paginated `ThreadListResponse` |
| POST | `/sessions/{session_id}/threads` | `open_thread` | `OpenSessionResponse` |
| GET | `/sessions/{session_id}/threads/{thread_id}` | `get_thread` | `ThreadSummary` |
| POST | `/sessions/{session_id}/close` | `close_session` | `CloseResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/close` | `close_thread` | `CloseResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/interrupt` | `interrupt_thread` | `InterruptResponse` |

For `open_session` in `resume` mode, an existing thread's persisted
`workspace_root` is authoritative. Omitting `workspace_root` resumes in that
workspace; supplying a different path fails with `workspace_conflict` rather
than moving the thread. Reopening an already active thread is an attachment to
the existing runtime and does not reconfigure its workspace.

Catalog lists use `limit` (1–100, default 100) and an opaque `cursor`.
`GET /sessions` returns `sessions`, `next_cursor`, `previous_cursor`, and
`event_cursor`, ordered by session ID; `workspace_root` optionally filters the
authoritative session workspace. `GET /workspaces` returns the same cursors and
`items`, ordered by workspace preference. `GET /workspaces/{workspace_id}/sessions`
and `GET /workspaces/archived-sessions` return paged `sessions` with the same
cursors and an `archived_session_ids` subset of that page. Workspace member pages
exclude archived sessions; `session_count` counts unarchived members. A null
page cursor marks the corresponding end. A page cursor is a position, not a
snapshot: changes or reordering can move items across pages. Use the returned
catalog event cursor and refresh affected pages on events; expired event replay
requires a fresh listing. Invalid page cursors return `invalid_catalog_cursor`.

Workspace and member reorder events identify the moved entity and its optional
before anchor. Archive events contain one `session_id` and `archived` flag.
Session summaries remain authoritative in the session store. Startup repairs
workspace membership in bounded batches; listing does not rescan the catalog.
The session change deduplication cache holds at most 256 summaries, an internal
budget rather than a measured optimum.

`GET /sessions/{session_id}/threads` returns `threads`, `previous_cursor`, and
`next_cursor`. It accepts `limit` (1–100), an opaque `cursor`, and optional
`parent_thread_id` and `kind` (`main` or `subagent`) filters. Filtering precedes
pagination; active threads that have not yet persisted are included. Threads
are ordered by ID, and cursor boundaries are positions rather than snapshots.
Use `kind=main&limit=1` to locate a session's main thread, or
`GET /sessions/{session_id}/threads/{thread_id}` for an exact thread.

## Messages, history, queue, and stream

The shared operation catalog exposes `agent.input.submit`,
`agent.input.inspect`, `agent.input.wait`, `agent.input.update`,
`agent.input.cancel`, and `agent.input.interrupt` for conversation input. Submit
uses `scope`, a client-generated `message_id`, and
`input` with `kind: "human"` and `content`. The reply reports the scheduled
target and whether that input already existed. Reusing an identity with
different content returns HTTP 409 `input_id_conflict`.
An optional `delivery` of `steer`, `next-step`, or `queue` overrides the
thread's configured `agentloop.default_delivery` for this input.

Inspect accepts the scope and returns queue status and pending inputs. Wait
accepts `scope`, `message_id`, and `timeout_seconds`. It returns the input's
terminal status and the available result. A timed-out wait returns HTTP 408
`wait_timeout` while the runtime continues processing the input. After
reopening the scope, the client can fetch a completed result by the same ID.
Update accepts `scope`, `message_id`, and `operation`. Use `replace` with an
optional `input` and `delivery` to change the pending body and target together.
Use `remove` to discard a pending input. Updates return the current queue
state. Updating an input that has left the queue returns HTTP 409
`input_not_pending`.
Cancel accepts `scope` and `message_id`. It removes a queued input or requests
an interruption of the running turn that owns that ID. Interrupt takes a scope
and stops its current turn. It returns `idle` when there is no running turn.
`agent.input.wait` reports the terminal result of a requested interruption.
The resource routes below continue to serve the Python clients.

For the common stream envelope, add `protocol_version=xbot.v4` to the thread
events URL. The shared lifecycle events are `turn/start` and `turn/end`.
Each carries the scope, a sequence, and a typed lifecycle payload. The terminal
status is `idle`, `cancelled`, or `error`. Both runtimes publish live text as
`assistant.delta` and provider reasoning as `assistant.reasoning`. The payload's
`event` holds `text`, `message_id`, and `offset`. Offsets count UTF-8 bytes
starting at zero, separately for each message and channel. Other event kinds
follow the runtime's plugin contracts.

On the Python event stream, `turn_usage=true` includes the reported turn
usage and the number of completed model requests in `turn_ended`. The Python
client requests these fields. The shared `xbot.v4` lifecycle envelope keeps
its existing shape.

Use `server.stream.inspect` to read `first_cursor` and `last_event_id` for a
scope. Add `snapshot=1` to read the retained window and close the response.
To resume, pass the last SSE event ID in `Last-Event-ID` or set `after`
explicitly. A cursor outside the retained window returns HTTP 409
`stream_cursor_expired`. Refresh the scope and read a new snapshot. For
durable results, use `agent.input.wait` with the original input ID.

`agent.input.recovery.list` takes a thread scope and returns `items` in
newest-first order. Each item has a `message_id` and a short `preview`.
`agent.input.recovery.read` takes that `scope` and `message_id` and returns
the full `content` when available. These operations read text interrupted
while queued in the shared journal. The TUI's `/recover` puts the selected
text in the composer for review and explicit submission.
With `literal: true`, `agent.input.submit` treats a leading slash as part
of the message on both runtimes. Use `command.execute_raw` to run commands.

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/threads/{thread_id}/messages` | `list_messages` | cursor-paginated `HistoryPage[ConversationRecord]` |
| GET | `/sessions/{session_id}/threads/{thread_id}/display-messages` | `display_messages_endpoint` | cursor-paginated `HistoryPage[DisplayRecord]` previews |
| GET | `/sessions/{session_id}/threads/{thread_id}/display-messages/{message_id}/body` | `display_body_endpoint` | one bounded display field page |
| GET | `/sessions/{session_id}/threads/{thread_id}/trajectory` | `list_trajectory` | append-order `TrajectoryRead` |
| GET | `/sessions/{session_id}/threads/{thread_id}/artifacts/{artifact_id:path}` | `get_artifact` | artifact bytes with media headers |
| POST | `/sessions/{session_id}/threads/{thread_id}/messages` | `send_message` | `202 Accepted` command submission |
| POST | `/sessions/{session_id}/threads/{thread_id}/history/clear` | `clear_thread_history` | `HistoryMutation` |
| POST | `/sessions/{session_id}/threads/{thread_id}/history/undo` | `undo_thread_history` | `HistoryMutation` |
| POST | `/sessions/{session_id}/threads/{thread_id}/history/regenerate` | `regenerate_message` | `202 Accepted` command submission |
| GET | `/sessions/{session_id}/threads/{thread_id}/queue` | `list_pending_inputs` | `PendingInputListResponse` |
| PATCH | `/sessions/{session_id}/threads/{thread_id}/queue/{message_id}` | `update_pending_input` | updated `PendingInputListResponse` |
| GET | `/sessions/{session_id}/threads/{thread_id}/events` | `stream_events` | replay/live SSE stream |

### History items and windowed reads

History reads and completed live-message events use the same discriminated
`ConversationRecord` projection (`human_input`, `runtime_notice`, `assistant`,
`tool`, or `compaction_summary`). Each record's required `id` is the canonical
conversation-message identity, so clients can merge live and paged records
without inventing a second identity. Trajectory positions remain a separate
identity for append-log entries and are not substituted for message IDs.

`display-messages` is a separate presentation contract: each field carries a
bounded preview and full length, not a complete `ConversationRecord`. Its body
endpoint accepts `field`, `offset`, and `limit` and returns one page. Message
fields use character offsets; `artifact:<id>` fields for referenced text tool
artifacts use byte offsets and UTF-8 replacement decoding. Original records and
artifact downloads remain available through their full-content endpoints.

A client that does not want the whole conversation asks for a bounded window:

- `POST /sessions` (`open_session`) and `POST .../threads` (`open_thread`) accept
  `history_limit` (1-500) and `include_history` (default `true`). Set
  `include_history=false` to omit the history body from the attach snapshot. The response's `history` is a `HistoryPage` with the
  newest that many records and `older_cursor` naming the page before them; the
  cursor is `null` when the window already holds the beginning.
- `GET .../messages?limit=N` reads the newest `N` records. `cursor` accepts
  either `older_cursor` or `newer_cursor` from a previous page. The respective
  cursor is `null` at the beginning or end of the transcript. `before_id` and
  `after_id` read a page adjacent to a canonical message ID; pass at most one
  of these anchors or `cursor`. Appending records leaves a cursor valid; a rewrite (`/history/undo`,
  `/history/clear`, compaction) invalidates it, and the read then answers
  `invalid_cursor` rather than a page from a different history.
- History clear/undo responses return `HistoryMutation(removed_turns, history,
  stats)`. Its `history` is the same `HistoryPage` used by attach and
  `/messages`; clear also accepts the optional `history_limit` query parameter.
- `GET .../trajectory` returns `TrajectoryRead(page=HistoryPage[TrajectoryEntry],
  newest_position=...)` and also accepts `before=<position>` as an absolute
  anchor, which is what a client uses once it has released the front of its own
  window. A newly opened thread with no persisted records returns an empty
  page with `newest_position=0`; an unknown thread returns not found.

`MessageRequest` supports `content`, `request_id`, `delivery`, `media`, and
`attachments`. Omit `delivery` to use the thread's configured default.
Set it to `steer` to interrupt generation, `next-step` to deliver after
the current step, or `queue` to start a later turn. Each media upload contains base64 `data`,
`media_type`, and an optional `name`. A media-only message is valid. Persisted
inputs and history records expose `media` as complete `ArtifactRef` values
(`id`, `kind`, `media_type`, `name`, `size`, `sha256`); download the original bytes
through the artifact endpoint. Base64 belongs to the upload request. Model
requests resolve logical references to current absolute paths and encode bytes
at the provider boundary. Current adapters support their declared text and image
inputs; unsupported media is reported before a provider request is sent.

SSE envelopes carry sequence, session,
thread, typed event scope, kind, and payload. A `turn` scope carries the
independent `turn_id`; it is not the message's `request_id` or an interaction
id. The event stream is replayable from an opaque `after` cursor; an expired
cursor is an explicit conflict, not silent truncation.

Message and regeneration POSTs are command submissions and always return
`202 Accepted`, regardless of `Accept`. Subscribe to `GET .../events` for all
turn, tool, background-task, and regeneration events; it is the sole SSE
transport and supports replay through the `after` cursor.

Each connection owns only its cursor over the session's authoritative event
log. Closing the connection releases that cursor; it does not cancel the
session turn or any background job.

An attached session SSE consumer receives every live frame in sequence while
its cursor remains inside the retained replay window. The live notification is
only a bounded wakeup; a slow consumer is never silently truncated or
detached. If it falls behind the replay window, the server returns an
explicit cursor conflict. Clients should keep network reading independent
from expensive rendering and recover from a cursor conflict with the session
snapshot's returned `event_cursor`.

Queued and steering inputs use the same replayable stream as conversation
output. `input_accepted`, `input_claimed`, and `input_consumed` carry
`{"message_ids": [...]}` (and `target` for acceptance), allowing a client to
show delivery progress after reconnect. `input_consumed` is emitted from the
typed Inbox commit boundary; it is not an Engine-private marker.

The trajectory endpoint is the cold-replay source for clients that present a
unified activity stream. Its opaque cursor remains valid when new records are
appended. Each item is a discriminated `message`, `surface_replace`, or `event`
record with a monotonic `position`; clients fold replacement records instead
of treating them as additional chat messages.

Request/response schemas, cursor constraints, error codes, and router examples
are intentionally maintained in the skill rather than duplicated here.

```json
{
  "protocol_version": "xbotv2.v3",
  "session_id": "<session>",
  "thread_id": "<thread>",
  "sequence": 17,
  "scope": {"kind": "turn", "turn_id": "<turn>"},
  "kind": "assistant_completed | tool_completed | usage_updated | turn_ended | ...",
  "payload": {}
}
```

A `model_stream_restarted` frame marks replacement of unfinished output in
the current model step. The payload contains `retry` (one-based retry count)
and `discarded_call_ids` (an array of provisional tool call IDs). Clear the
current draft and those provisional calls before applying subsequent deltas.
Text and reasoning offsets restart at zero. Keep committed entries and the SSE
cursor. The server retries the provider request, so clients must not resubmit
the user input. Reconnecting an SSE subscription alone does not reset a draft.

Loop outputs are owned by `agentloop/outputs.py`, live session events by
`session/events.py`, and capability events by their producing plugin. HTTP
modules own transport envelopes and routes, not runtime event definitions.
The SSE adapter projects completed messages into canonical conversation
records and otherwise serializes the producer's event fields without `kind`
(already carried by the envelope). Clients validate that payload with the
corresponding producer-owned type, use `sequence` for ordering, and surface
an unsupported kind instead of silently skipping it.

## Interactions

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/interactions/pending` | `list_pending_interactions` | `PendingSessionInteractions` |
| POST | `/sessions/{session_id}/threads/{thread_id}/interactions/permission-response` | `respond_permission` | `InteractionResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/interactions/permission-review/takeover` | `take_over_permission_review` | `bool` |
| POST | `/sessions/{session_id}/threads/{thread_id}/interactions/user-input` | `respond_user_input` | `InteractionResponse` |

Permission response bodies are owned by `permissions`; user-input bodies are
owned by `interactions`. A response ID is opaque and is not parsed by clients.
The session-level list returns pending requests in active threads as
`{thread_id, request}` items. Use the originating `thread_id` when responding.
Each thread's stream and pending list still report its own requests.

The takeover body accepts an optional `request_id`. A main thread may take
over its own or a child thread's current review. Use the ID when known so a
delayed action cannot take over a newer request. `true` means the takeover was
accepted. `false` means there was no matching
interruptible review. Wait for the ordinary permission request in the origin
thread before sending a response. Takeover leaves the turn running and the
session's review mode unchanged.

## Commands and Tools

The Python client sends a fresh UUID in `X-Command-Receipt` with each command.
If the connection drops before a reply arrives, it retrieves the result with
`GET /sessions/{session_id}/threads/{thread_id}/commands/results/{receipt}`.
This read waits for a running command and never executes it again. The server
holds up to 32 receipts in memory and expires each 30 seconds after completion.
A missing receipt returns 404. Check the thread before submitting again.

The command plane exposes server command discovery and execution. The catalogue
shape is stable, while entries vary by active thread and loaded plugins. Client
commands may also appear in the catalogue, but they are local affordances and
are not executable through these HTTP routes. In the Textual TUI, `/help` is a
local command which lists local commands and the current server catalogue, and
`/help <command>` shows the selected entry's usage, parameters, and examples;
see [Clients and runtime behavior](clients.md). Third-party HTTP clients must
not assume TUI-local handlers exist.

| Field | Meaning |
|---|---|
| `name` / `slash` | the command and its `/` form |
| `kind` | who runs it: `client` (local affordance), `server` (this resource), `prompt` (submit the line as a message) |
| `description` / `usage` / `examples` / `parameters` | what the user reads |
| `effects` | what running it can touch (`history`, `thread`, `agents`, `jobs`, `commands`, `sessions`, `policy`), declared *before* it runs |
| `exclusive` | whether it must run while nothing else is |

`POST` takes **one line, exactly as typed**: `{"raw": "/model use m2"}`. The
server resolves the name from its own catalogue and hands the rest to the
command unchanged; a line the command cannot parse comes back as an error
*result* (`status: "error"`, with the reason in `message`), not as a transport
failure. There is no `kind` in the request: the catalogue already says who runs
the line, and repeating it in every client would be a second implementation of
the same rule. The route resolves against the server catalogue and dispatches
server commands; prompt entries are submitted through the message endpoint by a
client, and client entries never execute through this route. The returned
`effects` are the handler-reported changes for a successful (`status: "ok"`)
execution; error responses omit them. Do not infer effects from the command's
name or declaration alone.

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/threads/{thread_id}/commands` | `list_commands` | `CommandListResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/commands` | `run_command` | `CommandResponse` |
| GET | `/sessions/{session_id}/threads/{thread_id}/tools` | `list_tools` | `ToolListResponse` |

With `xbot.v4`, read the scoped command catalog from the GET route and use
`command.execute_raw` through `/operations` with `session_id`, `thread_id`, and
`raw` to run a registered server command. For example, `/goal status` reads the
active scope's goal. The result exposes `command`, `status`, `message`,
`effects`, and `include_client_commands`. Preserve `raw` as typed. The command
owner resolves its name and interprets its arguments. An empty command returns
400, while an unknown command returns a command result with `status: "error"`.

## Agent and model selection

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/threads/{thread_id}/agents` | `list_agents` | `AgentListResponse` |
| PUT | `/sessions/{session_id}/threads/{thread_id}/agent` | `select_agent` | `AgentSelectionResponse` |
| GET | `/providers` | `list_providers` | `ProviderCatalog` |
| PUT | `/sessions/{session_id}/threads/{thread_id}/provider` | `select_provider` | `ProviderSelectionResponse` |
| PUT | `/sessions/{session_id}/threads/{thread_id}/effort` | `select_effort` | `EffortSelectionResponse` |

`ProviderCatalog.providers` lists configurations that passed loading. `warnings` lists provider configuration diagnostics. In a session, `/provider list` reports diagnostics for that session's mounted configuration along with the valid choices.

Agent definitions use the `agent:<name>` configuration resource in global
or workspace scope. Its document content is Markdown with YAML frontmatter.
Saves validate the definition, reject stale revisions, and refresh the
current session's Agent catalogs. Select the Agent again to apply its
updated definition.

## Todo and jobs

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/threads/{thread_id}/todos` | `get_todos` | Todo response |
| GET | `/sessions/{session_id}/threads/{thread_id}/jobs` | `list_jobs` | `JobListResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/jobs/{job_id}/stop` | `stop_job` | `JobStopResponse` |
| POST | `/sessions/{session_id}/threads/{thread_id}/jobs/stop` | `stop_all_jobs` | `JobStopResponse` |

## Plugin configuration

Configuration resource owners publish a catalog at `GET /sessions/{session_id}/threads/{thread_id}/configuration`. Each resource supplies its id, title, supported scopes, format, and a description of when changes apply. Read and replace a document using `GET` and `PUT /sessions/{session_id}/threads/{thread_id}/configuration/{resource_id}?scope=...`. A document contains `id`, `scope`, `revision`, `content`, and optional `config_schema`. The PUT body is the document returned by GET with edited content. Stale revisions return 409; unknown resources return 404. The raw plugin overlay uses the same merge and validation path as `configuration.apply` before writing. Its `source` identifies the file being edited.

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/sessions/{session_id}/threads/{thread_id}/plugin-config?scope=global\|workspace\|session` | `list_plugin_config` | `PluginConfigCatalog` |
| PATCH | `/sessions/{session_id}/threads/{thread_id}/plugin-config/{plugin_id}?scope=global\|workspace\|session` | `update_plugin_config` | updated `PluginConfigCatalog` |

The catalog is built from the loaded plugin tree. Each entry carries the
plugin-declared JSON Schema, the raw configuration at the selected layer, the
effective merged value, and an opaque content revision. The Web client uses
the same generic editor for every plugin; it does not contain plugin-name
specific controls. A PATCH must send the revision returned by GET, so a stale
tab receives `plugin_config_conflict` rather than overwriting another edit.
Use the `permissions` and `sandbox` entries to edit each plugin's policy.
Both read the session configuration on reopen and apply session updates to
active threads.

`global` writes `<data-dir>/config/plugins.yaml`, `workspace` writes the
active workspace `.xbot/plugins.yaml`, and `session` writes the active
session `sessions/<session_id>/config.yaml`. These are overlays of the same
plugin declaration grammar. Resolution is always:

```text
xcore.yaml → data/config/plugins.yaml → workspace/.xbot/plugins.yaml
           → sessions/<session_id>/config.yaml → in-memory launch overrides
```

The update is validated against the declared XCore schema and written
atomically. Global/workspace changes affect later application starts; session
changes affect that session's next runtime. It is not a live reload mechanism.
Plugins without a producer `Config` schema are listed but explicitly
read-only. Provider secrets and plugin-specific constraints not expressible by
the declared schema remain server-owned limitations rather than being guessed
by the client. External plugins follow the normal workspace `plugins.yaml`
tree and Python import environment; the catalog does not introduce a second
plugin-directory discovery mechanism.

## Workspaces and directories

| Method | Path | Operation | Result |
|---|---|---|---|
| GET | `/directories` | `list_workspace_directories` | `DirectoryListing` |
| GET | `/workspaces` | `list_workspaces` | `WorkspaceListResponse` |
| GET | `/workspaces/events` | `stream_workspace_events` | catalog SSE stream |
| GET | `/workspaces/{workspace_id}/sessions` | `list_workspace_sessions` | `WorkspaceSessionPageResponse` |
| GET | `/workspaces/archived-sessions` | `list_archived_sessions` | `WorkspaceSessionPageResponse` |
| POST | `/workspaces` | `create_workspace` | `WorkspaceCreateResponse` |
| PATCH | `/workspaces/{workspace_id}` | `rename_workspace` | `WorkspaceResponse` |
| DELETE | `/workspaces/{workspace_id}` | `delete_workspace` | `WorkspaceDeleteResponse` |
| POST | `/workspaces/{workspace_id}/order` | `reorder_workspace` | `WorkspaceOrderResponse` |
| POST | `/workspaces/{workspace_id}/sessions/{session_id}/order` | `reorder_workspace_session` | `WorkspaceResponse` |
| PUT | `/sessions/{session_id}/archive` | `archive_session` | `ArchivedSessionsResponse` |
| DELETE | `/sessions/{session_id}/archive` | `unarchive_session` | `ArchivedSessionsResponse` |

## Errors and compatibility

All route errors use the shared `ErrorResponse` envelope with a stable code,
message, details, and retryability. Wire models reject unknown fields where
declared. `POST /hello` negotiates `PROTOCOL_VERSION`; clients must not infer
feature support from a route's incidental HTTP status.
