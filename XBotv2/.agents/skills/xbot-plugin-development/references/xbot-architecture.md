# XBot Python runtime architecture

## Scope and entry points

`XBotv2.runtime.open_runtime` starts one independent XCore root. CLI, HTTP
and ACP compose the same Python core. A process owns shared services and
carrier listeners. A session owns writer lifetime and child coordination.
Thread scopes own Agent selection, model context, inbox, tool registry,
event stream and live interactions. Session and thread facilities share an
HTTP contract. A session or thread ID addresses persistent data, while an
active scope represents a live runtime.

`SESSIONS.open` and `open_thread` return XCore Context objects. Transports
locate the target thread through `SESSIONS` and resolve the responsible
service. Session owns identity and lifecycle. Agents resolves the role and
model selection. AgentLoop constructs and runs the Engine. Provider
adapters normalize their own stream, retries, tools, and usage.

## Plugin ownership and composition

Owners organize declarations in `api/`, implementation in `impl/`, design
in `doc/`, and focused tests beside them. Import another owner's public
API. An `impl/plugin.py` can declare `mount_process`, `mount_session` and
`mount_thread` with explicit `inject`, `provide`, and optional `Config`.
The loader mounts the declared facet at its correct scope. An optional
facet can fail and dispose its own effects. A required dependency or
activation failure prevents opening that scope.

Embedded core-only composition declares Persistence, Session, LLM,
AgentLoop, Config, Agents, Server, and CoreTools in
`XBotv2.runtime.CORE_PLUGINS`. Normal composition resolves the configured
tree. `--no-plugins` omits entries declared optional. These are different
startup modes. Use the actual tree and role to determine available behavior.

Thread facets opt in to delegation with `supports_subagents = True`.
`required_in_subagents = True` preserves an active parent facet required
for descendants. Permissions and Sandbox declare this to preserve their
boundary. Role settings are collected through the Agent settings hook.
Ownership follows the active plugin and its scope. Dynamic registrations
and event listeners are disposed with their owner.

## Runtime decisions and durability

AgentLoop owns the tool registry and dispatch pipeline. Commands owns
human slash commands. The plugin that contributes a prompt fragment or hook
also owns its lifecycle. Session-level client discovery of pending approvals
leaves each interaction owned by its starting thread. UI state and event
replay windows are projections. They are separate from model context and
durable conversation history.

Persistence provides scoped owner schemas, queries, transactions, pagination
and writer leases. AgentLoop, Session, Goal, Todo, Team, Jobs, Permissions,
Usage, and other durable owners declare their own data. A session fork
coordinates owner copies through public storage contracts. Durable positions
index conversation pages and the active working set is restored on demand.
[Storage details](session-trace.md)

Closing stops new work, drains live turns and resources, disposes effects,
then releases ownership. Child scopes wake on demand and reusing a saved
child preserves its thread identity. Plugin effects and runtime caches
follow their owning scope. See [built-in owners](../../../../docs/plugins.md#bundled-plugin-contracts) for the
service map.
