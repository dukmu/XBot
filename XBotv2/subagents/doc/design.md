# Subagents

The `subagents` tool group exposes `subagent` and `interact`. Use `subagent` to spawn a child with a stable thread ID, list direct children, or browse visible Agent definitions. Use `interact` to send a message, wait for child state, interrupt, close, or resume. `send` accepts `queue` or `steer`, and wait accepts `any` or `all`. Wait, interrupt, close, and resume operate on direct children. Live threads in the same session can exchange messages. Closing a child releases its live slot and preserves its history for resume or `/thread` inspection.

Clients can call `subagent.spawn`, `subagent.list`, and `subagent.interact` through `/operations`. The list request accepts `session_id` and `parent_thread_id`. Spawn and interaction return the scoped thread record with `thread_id`, `agent`, `state`, `session_id`, and `parent_thread_id`. A wait returns `reason` and the selected `threads`. The operations belong to the `subagents` capability, version 8.

A new shared data root stores child identities, parent links, Agent and model selection, completed conversation history, and referenced artifacts. Reopen the session in either runtime and use `/thread` to inspect history. In the main thread, `/recover-children [thread-id]` shows active or interrupted inputs and distinguishes queued inputs from ones that entered a turn. Handoff starts from the last completed turn. Check prior effects, then use `interact` with `resume` and `send` to submit a new input to the original thread ID.

In the main thread, `/recover-tools`, `/tool-history`, and `/changes` include records with their originating child thread. The `recover_tools` tool is also available to the child and shows its own stopped executions. A dispatched call without a saved result has an unknown outcome. Use the saved output and diff, or check the workspace, before submitting replacement work.

Subagents provides continuous child threads through the standard tool registry. The session owns each child runtime, its inbox and conversation archive. Inputs use the ordinary AgentLoop submission path; child tasks are not jobs.

`spawn_subagent` returns a stable thread ID and acceptance status. `send_message` delivers a steer without waking an idle child; `followup_task` starts another task on the same thread. `list_subagents`, `wait_subagent`, `read_subagent`, `cancel_subagent`, and `close_subagent` use thread IDs. Wait defaults to any active direct child and can return ready, empty, timeout, or steered. Reading pages the latest completed response from the archive using a character cursor. An unfinished archived task without a matching live execution or pending input is reported as interrupted. Cancelling retains the thread; closing releases its live slot.

`SubagentsConfig.max_live_threads` defaults to `None`, allowing unlimited live child threads. A limit counts all open child threads in a session, including idle and nested children. Reopening a child consumes a slot again. Zero disables new child activation. `timeout_seconds` defaults to 600. The common spawn operation can override the child deadline, and zero disables the deadline. An `interact` wait timeout limits the wait itself.

`list_subagents` accepts `limit` (1–100, default 100) and an optional opaque
`cursor`. Its JSON text result contains `items` with each direct child's thread
ID, state, and agent, plus `previous_cursor` and `next_cursor`. Pass either
cursor to fetch another page; null marks that end. The order is thread ID, and
pages reflect live changes rather than a fixed snapshot.
