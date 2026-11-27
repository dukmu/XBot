# Subagents

## Plugin contract

### Loading and configuration

Tree `subagents` is optional. A session coordinator and thread control facet are mounted. The bundled timeout is 600 seconds and `max_live_threads: null` leaves that cap unset.

### Public surfaces and ownership

`SUBAGENTS` and `SUBAGENT_CONTROL` provide delegation and lifecycle operations. Tools in the `subagents` group and server operations expose the same owned children.

### Events and failure behavior

Owner lifecycle and child completion facts use the client/runtime event path. Wake and follow-up address an explicit thread. A child approval is routed to the requesting child and is reviewable in the TUI.

### Model context and cache

A child builds a separate model request under the parent's capability ceiling. In the invoking thread, `CONTEXT_COMPONENTS_BUILT` contributes `xbot.subagents` at system stage `context_suffix` only when a launch Tool and a non-hidden eligible role exist. Editing the visible catalog or removing the launch Tool can change the system prefix. Client transcript inspection contributes nothing. Reads, waits and deliveries reach the requesting model through their own results.

### State and lifecycle

Persisted identities and records survive runtime unload. The coordinator opens and wakes children as needed. Live task handles, waits and lease ownership drain on close.

### Verification

Use `subagents/tests/test_subagents.py` for lifecycle and reuse, plus `tests/tui/test_app_real_server.py` for read-only inspection across restart.

The `subagents` tool group exposes `subagent` and `interact`. Use `subagent` to spawn a child with a stable thread ID, list direct children, or browse visible Agent definitions. Use `interact` to send a message, wait for child state, interrupt, close, or resume. `send` accepts `queue` or `steer`, and wait accepts `any` or `all`. Wait, interrupt, close, and resume operate on direct children. Live threads in the same session can exchange messages. Closing a child releases its live slot and preserves its history for resume or `/thread` inspection.

Clients can call `subagent.spawn`, `subagent.list`, and `subagent.interact` through `/operations`. The list request accepts `session_id` and `parent_thread_id`. Spawn and interaction return the scoped thread record with `thread_id`, `agent`, `state`, `session_id`, and `parent_thread_id`. A wait returns `reason` and the selected `threads`. The operations belong to the `subagents` capability, version 8.

A new shared data root stores child identities, parent links, Agent and model selection, completed conversation history, and referenced artifacts. Reopen the session in either runtime and use `/thread` to inspect history. In the main thread, `/recover-children [thread-id]` shows active or interrupted inputs and distinguishes queued inputs from ones that entered a turn. Handoff starts from the last completed turn. Check prior effects, then use `interact` with `resume` and `send` to submit a new input to the original thread ID.

In the main thread, `/recover-tools`, `/tool-history`, and `/changes` include records with their originating child thread. The `recover_tools` tool is also available to the child and shows its own stopped executions. A dispatched call without a saved result has an unknown outcome. Use the saved output and diff, or check the workspace, before submitting replacement work.

Subagents provides continuous child threads through the standard tool registry. The session owns each child runtime, its inbox and conversation archive. Inputs use the ordinary AgentLoop submission path; child tasks are not jobs.

Delegation accepts Agent definitions with `mode: subagent` or `mode: all`.
A new child starts with the parent's current provider unless its definition
specifies a route. A resumed child uses its saved selection. A thread facet
opts in to delegation in its plugin declaration. The loader preserves any
parent facet declared mandatory for descendants. Active plugins validate the
Agent-level `plugin_config` they own.

The same tool registry enforces the child's role selection and the parent's
effective tools at disclosure and execution. Permissions and Sandbox compose
through the parent chain. TUI displays pending child approvals with their
thread of origin and submits decisions to the requesting thread's interaction
endpoint. Pending requests are kept out of the parent thread's event stream and
conversation.

`spawn_subagent` returns a stable thread ID and acceptance status. `send_message` delivers a steer without waking an idle child; `followup_task` starts another task on the same thread. `list_subagents`, `wait_subagent`, `read_subagent`, `cancel_subagent`, and `close_subagent` use thread IDs. Wait defaults to any active direct child and can return ready, empty, timeout, or steered. Reading pages the latest completed response from the archive using a character cursor. An unfinished archived task without a matching live execution or pending input is reported as interrupted. Cancelling retains the thread; closing releases its live slot.

`SubagentsConfig.max_live_threads` defaults to `None`, allowing unlimited live child threads. A limit counts all open child threads in a session, including idle and nested children. Reopening a child consumes a slot again. Zero disables new child activation. `timeout_seconds` defaults to 600. The common spawn operation can override the child deadline, and zero disables the deadline. An `interact` wait timeout limits the wait itself.

`list_subagents` accepts `limit` (1–100, default 100) and an optional opaque
`cursor`. Its JSON text result contains `items` with each direct child's thread
ID, state, and agent, plus `previous_cursor` and `next_cursor`. Pass either
cursor to fetch another page; null marks that end. The order is thread ID, and
pages reflect live changes rather than a fixed snapshot.
