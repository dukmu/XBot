# Sessions, history, and durable plugin data

## Read the product's records

Use `XBotv2.client.XBotClient` or the owner HTTP routes. Use the explicit
`session_id` and `thread_id` from the client. Textual can display the
conversation, inspect stopped operations, and open an archived child without
waking it. Session identity and Agent role identity are separate.

`GET /sessions/{session_id}/threads/{thread_id}/messages` pages conversation
records. `display-messages` returns previews and
`display-messages/{message_id}/body` pages a specific field. `trajectory`
reads records in append order. Opaque cursors belong to their read model.
Live event sequence, history IDs, and durable positions are independent.

The transcript keeps the work the user can review. The separate working set
holds the prompt context needed by the model. Compact writes an attributed
summary and retains recent complete turns and their tool relationships.
Reopening loads the saved working set. Large bodies, media, and shell output
can be read by range or reference. Restore uses persisted IDs and indexed
positions rather than reading every prior body.

## Storage ownership

The Python backend uses `<data-root>/storage/state.sqlite3` in WAL mode.
`XBotv2.persistence.api.contracts` exposes the store and scope types.
`XBotv2.persistence.api.orm` provides scoped Peewee models and transactions.
Session owns catalog and writer lifetime. AgentLoop owns conversation data,
working sets, inbox and execution facts. Rollout holds their bodies. SQLite
holds the positions and query metadata. Other plugins own their state.

- Declare Peewee `Record` classes and bind them once with
  `PERSISTENCE.bind(owner, *models)`.
- Open the bound models at `Global()`, `SessionScope(...)`, or
  `ThreadScope(...)`. Use the session's existing `SESSION_LEASE` for
  writes in a live runtime.
- Keep operations of a logical update inside one transaction. Use indexed
  Peewee expressions over `tx.relation(Model)`, a unique order, and a
  bounded `PageRequest` for large reads. Run synchronous I/O through the runtime file I/O helper.
- Handle `COPY_SESSION` for any owner with stored session/thread rows. The
  handler must copy or intentionally reset the owner's data and add its
  owner name to `event.completed`. An unhandled owner prevents publication
  of the staged fork. The public `copy_models` helper copies declared
  records in bounded pages.
- Use the owner archive or artifact contract for history, media, and
  large outputs. Use logical refs in persisted values. The active thread
  resolves them when building the model request.

For an external inspection, prefer the client APIs. A maintenance
application can explicitly use `open_store(..., mode="read_only")`.
Live session writers use the session's lease. Runtime provider clients,
waiters and task handles belong to the live scope.

## Recovery and portability

Use `/recover`, `/recover-children`, `/recover-tools`, or `/jobs history`
for the corresponding owner records. Reopening a session restores saved
state. Pending interactive decisions belong to the live requesting thread.
A dispatched action with no saved result has an unknown outcome.

Use `xbot session export` and `xbot session import` for a workset and its
referenced attachments. A new import creates a new session. See
[Using XBot](using-xbot.md) for the user workflow and
[Client/runtime](client-runtime.md) for HTTP semantics.
