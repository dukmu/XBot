# Choose an extension boundary

The [sample plugin](first-plugin.md) demonstrates composition. Use the
owning `api` contract for each additional integration, and check the
[owner contracts](../../../../docs/plugins.md#bundled-plugin-contracts) before taking a dependency.

## Register tools and commands

A typed callable passed to `Tool.from_function(handler)` defines the
provider schema. Inject dependencies into its owner before registration.
A keyword-only `ToolInvocation` parameter receives the canonical assistant message and Tool call IDs without
becoming a schema argument. Return `succeeded_text(text)` or
`failed_text(code, message)` as appropriate. Register through
`ctx.require(TOOLS).register(tool, owner=ctx)`. The registry checks duplicate
names and removes fiber-owned registrations on unload. Calling the handler
directly skips permission, sandbox, timeout, history and event processing. See [Tool contracts](tool-contracts.md) for metadata and output types.

Add `disclosure_group` for capabilities used on demand. Tool selection can
exclude even registered tools. Discovery only reveals available schemas.
A child thread needs an opt-in facet and a compatible parent tool
selection, permission policy and sandbox ceiling. A child request can ask
the human for approval within that boundary. A readiness listener cannot
grant those capabilities to itself.

For a human action register
`Command(name=…, description=…, handler=…, usage=…)` through `COMMANDS`.
The default kind is `server`. Its async handler receives the raw argument
string and returns `CommandResult(message, status, effects)`. Use
`split_command_args` for quoted tokens and return usage for invalid input.
A `prompt` command has no handler and enters normal input processing. A
`client` command runs where the UI lives. Share a domain method when a tool
and command perform the same business action.

## Publish a fact or intercept a hook

Publish a typed key once in the owner's public module and import that
same object in consumers.

```python
from dataclasses import dataclass
from xcore.api.events import EventKey

@dataclass(frozen=True, slots=True)
class NoteSaved:
    note_id: str

NOTE_SAVED = EventKey[NoteSaved]("example.notes/saved")
```

Commit the change, then `await events.emit(NOTE_SAVED, NoteSaved(note_id))`
from the owning fiber. Consumers attach `ctx.on(NOTE_SAVED, handler)` in
the declared scope. `emit` awaits listeners in order and propagates a
failure. A post-commit listener failure therefore leaves the owner change
committed. Keep external side effects idempotent. A typed in-memory event
has no durable replay or delivery guarantee. For a workflow that requires
retryable delivery, persist its delivery state with the owner.

Use an existing hook's declared return type for interception. XCore's
`serial` stops at the first value other than `None` and `False`. Even 0 and
an empty list stop dispatch. In an AgentLoop short-circuit hook,
returning a `Keep…` result stops other interceptors too. Return `None` to
observe and continue. `CONTEXT_COMPONENTS_BUILT` uses `emit`. It shares
one build-scoped mutable component list with all listeners.

Declare the publisher, payload and visibility when introducing an event.
Events stay in the publishing scope by default. Ancestors may subscribe
to descendants explicitly. A sibling requires a deliberate owner-level
routing contract. For client notices use the existing owner projection,
such as `RUNTIME_EVENT` with the supported `ClientNotice` model. For a
question use `INTERACTIONS` and its pending resolution path. For model-visible
data use the [context or inbox](context-and-cache.md) surface. These choices
have different reconnect, persistence, model visibility and wake behavior.

## Bind owner data and release resources

Declare Peewee `Record` models and bind them with
`PERSISTENCE.bind(owner, *models)` in a process facet. Publish the resulting
`Models` under your own key if another facet needs it. A thread
facet can open `domain.at(ThreadScope(session_id, thread_id), lease)`
using `THREAD_INFO` and `SESSION_LEASE`. See the
[release-note implementation](../assets/release-note/src/xbot_release_note/plugin.py)
for a transaction with exact key deduplication. Use indexed bounded
`PageRequest(rows, bytes, after)` reads when a collection can grow.
`run_file_io` moves synchronous store work off the event loop. Transaction
objects are valid only inside their synchronous callback.

A process owner with session or thread rows must handle `COPY_SESSION`.
Session supplies scope identities and both leases. Clean-copy and intentional
reset policies both finish by adding the owner to `event.completed`.
Missing owners fail the staged fork with `fork_owner_unavailable`. Use
`copy_models` for bounded copying of declared models. Persist logical
artifact IDs. AgentLoop resolves authorized originals for its working set.
Keep pending waits, live streams, child handles and provider clients in
their owning fibers. Use `pre_stop` to stop intake and drain existing work,
then `dispose` to free resources. Register cleanup immediately after
acquisition so failed activation unwinds it.

## Apply config and choose a scope

Declare a Pydantic model with explicit defaults and constraints and use
`ConfigDict(extra="forbid")` when unknown keys should fail. Expose a
supported live update through `SETTINGS` and `PLUGIN_CONFIG_CHANGED`.
The change payload identifies the tree ID. The consumer reads and validates
its own effective config under its own scope. An Agent Markdown override
is a separate typed contribution through `COLLECT_AGENT_PLUGIN_SETTINGS`
for supported fields. For changes that require remount,
document the valid entry point for that action.

A required service consumer declares `inject`, resolves it once during
composition, and holds a narrow object or Protocol. A true optional
service has a defined mode when it is absent. For a dynamic integration
that should exist only while another service is mounted, use a nested
`ctx.inject` and let XCore remove its effects when that dependency unloads.
This is how owners such as Sandbox add commands without turning the
command registry into a requirement of the enforcement capability.
