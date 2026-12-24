# Subagents

## Plugin contract

### Loading and configuration

Tree `subagents` is optional. A session coordinator and thread control facet are mounted. The bundled timeout is 600 seconds and `max_live_threads: null` leaves that cap unset.

### Public surfaces and ownership

`SUBAGENTS` and `SUBAGENT_CONTROL` provide delegation and lifecycle operations. Tools in the `subagents` group and server operations expose the same owned children.

### Events and failure behavior

Owner lifecycle and child completion facts use the client/runtime event path. Wake and follow-up address an explicit thread. A child approval is routed to the requesting child and is reviewable in the TUI.

### Model context and cache

A child builds a separate model request under the parent's capability ceiling. In the invoking thread, `CONTEXT_COMPONENTS_BUILT` contributes `xbot.subagents` at system stage `context_suffix` only when a launch Tool and a non-hidden eligible role exist. Use `subagent(action='agents')` to read current role names and descriptions. Editing a description leaves system instructions stable. Removing the capability can change them. Client transcript inspection contributes nothing. Reads, waits and deliveries reach the requesting model through their own results.

### State and lifecycle

Persisted identities and records survive runtime unload. The coordinator opens and wakes children as needed. Live task handles, waits and lease ownership drain on close.

### Verification

Use `subagents/tests/test_subagents.py` for lifecycle and reuse, plus `tests/tui/test_app_real_server.py` for read-only inspection across restart.

The `subagents` tool group exposes two tools. Use `subagent` to spawn a child,
list direct children, or browse available roles. A list call takes a limit
(default 100) and returns `items`, `previous_cursor`, and `next_cursor`. Pass a
cursor to visit the adjacent page. Inspect a child by its thread ID or an agent
by its name. Inspect with neither to see the selectable model routes.
Inspecting a role or the route list also shows the default child-task timeout.
Discover `list_models` from the `models` tool group to look up locally
configured providers, credentials status, model names, and reasoning tiers.

Use `interact` to send work, wait, read a result, interrupt, close, or resume.
Send accepts `steer` (default), `next-step`, or `queue`. Steer interrupts
model generation, next-step waits for the current step, and queue starts a
later turn. Set `wake=false` to leave a message for the
child's next work, or `reopen=true` to reopen a closed direct child. Live
threads in the same session can send messages to one another. Wait, read,
interrupt, close, and resume require a direct child. Wait supports any or all
of the selected children, and returns when the selected work is ready, the
wait times out, or a new instruction steers the caller. Read returns the
latest completed task reply with a character cursor for long replies.
Each completed child task adds one notice to the parent thread. It reports
the child thread and its status. An ongoing parent turn reads it at the next
step. An idle parent starts a turn to read it. Read the reply with that child
thread ID before integrating the result.
Closing a child releases its live slot and preserves its history.

Clients use `subagent.spawn`, `subagent.list`, and `subagent.interact` through
`/operations`. They use the same child ownership and task handling as the
tools. The list request can filter by session and parent thread. A wait
returns its reason and selected thread records. A read returns the task
status, text, and the next cursor when more text is available.

The session stores child identities, parent links, role and model selection,
conversation history, and referenced artifacts. Reopen the session and use
`/thread` to inspect a child's transcript. The child can use `archive_records`
for its own canonical JSONL records. Verify any workspace effects before using
`interact` to resume or send follow-up input to the original thread ID.

Subagents provides continuous child threads through the standard tool registry. The session owns each child runtime, its inbox and conversation archive. Inputs use the ordinary AgentLoop submission path; child tasks are not jobs.

Delegation accepts Agent definitions with `mode: subagent` or `mode: all`.
A new child inherits the parent's provider, model and effort where its role
leaves them unspecified. Spawn can provide `provider` and `model` together or
override `reasoning_effort` for the effective route. An explicit route change
without an effort uses the selected model's default. Configure explicit
choices in `subagents.config.allowed_model_routes` as `{provider, model}` pairs.
An empty list permits explicit selection of the parent's current route. A
resumed child uses its saved selection. A thread facet
opts in to delegation in its plugin declaration. The loader preserves any
parent facet declared mandatory for descendants. Active plugins validate the
Agent-level `plugin_config` they own.

The same tool registry enforces the child's role selection and the parent's
effective tools at disclosure and execution. Permissions and Sandbox compose
through the parent chain. TUI displays pending child approvals with their
thread of origin and submits decisions to the requesting thread's interaction
endpoint. Pending requests are kept out of the parent thread's event stream and
conversation.

`SubagentsConfig.max_live_threads` defaults to `None`, allowing unlimited live
child threads. A limit counts all open children in a session, including idle and
nested children. Reopening a child consumes a slot again. Zero disables new child
activation. `timeout_seconds` defaults to zero, which leaves the child run
without a deadline. Spawn can set a deadline for an individual task.
Sending a new task to an idle child uses the default
deadline. An `interact` wait timeout returns control to the caller while
the child continues. A zero wait timeout leaves the wait open until work is
ready or a new instruction steers the caller.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`timeout_seconds` controls the default child-run deadline, with zero
disabling that deadline. `max_live_threads` caps live child threads, with
null leaving it uncapped and zero disabling new live children.
`allowed_model_routes` is a list of `{provider, model}` mappings for
explicit child overrides. An empty list permits the parent's route.

```yaml
plugins:
- id: subagents
  config:
    timeout_seconds: 0
    max_live_threads: null
    allowed_model_routes: []
```

### Use an explicit catalog route


```yaml
plugins:
- id: subagents
  config:
    allowed_model_routes:
    - provider: opencode-go
      model: deepseek-v4.1-flash
```
