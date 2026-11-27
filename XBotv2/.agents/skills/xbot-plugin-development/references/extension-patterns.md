# XBot plugin extension patterns

Start with [First plugin](first-plugin.md) for composition and packaging.
Keep business logic in named service methods so tests and carriers can use
the same implementation.

## Agent Tool

```python
from dataclasses import replace
from XBotv2.agentloop.api.contracts import TOOLS
from XBotv2.core.api.tools import Tool, ToolOutcome, succeeded_text

async def greet(name: str) -> ToolOutcome:
    """Greet one person."""
    return succeeded_text(f"Hello, {name}.")

def mount_thread(ctx, config):
    tool = Tool.from_function(greet)
    ctx.require(TOOLS).register(replace(tool, disclosure_group="greetings"))

mount_thread.inject = (TOOLS,)
mount_thread.provide = ()
mount_thread.supports_subagents = True
```

A disclosure group is discovered through the registry when relevant to a
task. Register the Tool from its owning facet. Bind its dependencies before
registration, and use the normal permission and dispatch pipeline for
execution. Declare `supports_subagents` only for a thread facet whose
capability and effects fit delegated execution. The live parent Tool registry
also constrains child availability.

## Human commands and clients

Register `Command` through `COMMANDS` for a human action. Server commands
receive raw arguments and return `CommandResult`. Prompt commands expand
through the standard message path. Client commands stay in the client.
The client discovers the active catalog. See [Commands](plugins/commands.md).
Use the existing interaction owner when a Tool needs a decision or answer.

## Prompt hooks

```python
from XBotv2.agentloop.api.context import InlinePromptComponent, RequestNote
from XBotv2.agentloop.api.context_events import CONTEXT_COMPONENTS_BUILT

def contribute(context):
    context.components.append(InlinePromptComponent(
        "system_rules", "ledger", "Use signed amounts when reconciling invoices."
    ))

def add_audit_note(context, text: str):
    context.components.append(RequestNote(source="ledger", text=text))

def mount_thread(ctx, config):
    ctx.on(CONTEXT_COMPONENTS_BUILT, contribute)

mount_thread.inject = ()
mount_thread.provide = ()
```

Use a stable component for stable instructions. Append a source-attributed
`RequestNote` for request-specific facts when the owner has them. This
keeps per-turn content out of the system prefix and avoids writing synthetic
user input. Register both at the owner's lifecycle boundary. Typed event
payloads and outcomes belong in the owner's `api/`.

## Services and lifecycle

Define a narrow `Protocol` and `ServiceKey` in the owner's public module.
Publish the concrete object in the declaring facet. Consumers declare the
dependency in `inject` and resolve it once. Use `ctx.on` for typed events,
`ctx.effect` or registration ownership for reversible effects,
`ctx.pre_stop` to drain active work, and `ctx.dispose` to release resources.
Use an owner operation for a supported HTTP command and standard client
transport for delivery. Keep local actions at the client boundary.

## Durable data

```python
from XBotv2.persistence.api.contracts import Field, Global, Model, OwnerSchema, PERSISTENCE, ValueType

NOTES = Model(
    "notes", "global",
    (Field("id", ValueType.TEXT), Field("body", ValueType.TEXT)),
    ("id",),
)
SCHEMA = OwnerSchema("example_notes", 1, (NOTES,))

def bind_notes(ctx):
    return ctx.require(PERSISTENCE).bind(SCHEMA).at(Global())

def save_note(store, note_id: str, text: str):
    store.write(lambda tx: tx.insert(NOTES, {"id": note_id, "body": text}))
```

Bind this schema in the process facet with `PERSISTENCE` declared in
`inject`. Resolve a scoped service when composing a consumer. Async callers
use `run_file_io` from `XBotv2.core.api.file_io` for synchronous store work.
For session or thread data, use the owner's scope and the existing session
lease. Declare indexes and bounded pages for reads that grow. See
[Sessions and storage](session-trace.md).

## Configuration and role overrides

Declare a Pydantic `Config` for a facet. Use `SETTINGS` for supported live
configuration and subscribe to `PLUGIN_CONFIG_CHANGED` when the owner
supports applying an update. A plugin can register a validator for its
Agent Markdown entry through `COLLECT_AGENT_PLUGIN_SETTINGS`. Publish
tool availability and prompt contributions through the same active owner.

Verify composition, the actual user/tool entry point, lifecycle cleanup,
and packaging with the [development checklist](usage-guidance.md).
