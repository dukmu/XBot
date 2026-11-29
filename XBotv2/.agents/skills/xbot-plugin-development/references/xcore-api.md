# XCore primitives used by XBot plugins

Import from `xcore.api` in an XBot plugin. An installed XBot wheel includes
XCore in the same environment. A source checkout also has XCore's own
reference under `XCore/docs/features/`.

## Compose one owner facet

XCore's own composition API takes functions and callable objects through
`ctx.plugin`. XBot's loader uses module-level `mount_process`,
`mount_session` and `mount_thread` declarations. `@facet` carries
`inject`, `optional`, `provide`, and `config` alongside the implementation.
Set `supports_subagents=True` on a thread facet when it should mount on a child. Use a Pydantic model for
config validation. The loader verifies dependencies and declared public
exports at activation. [First plugin](first-plugin.md) shows a shipped
module and entry-point metadata.

XCore tracks a fiber for each registration. Required dependencies make a
fiber pending until services are ready. A required provider's unload
releases its consumers. XBot session and thread scopes have independent
lifetimes and explicit service isolation. A parent's service can be visible
if the child has no corresponding isolated key. The loader reserves
declared scope exports so a disabled local provider cannot accidentally
resolve to an unrelated parent implementation.

## Resolve and publish a service

```python
from typing import Protocol
from xcore.api.services import ServiceKey

class NotesPort(Protocol):
    async def latest(self) -> str: ...

NOTES = ServiceKey[NotesPort]("example.notes")
```

A provider with `provide=(NOTES,)` calls `ctx.provide(NOTES, service)`.
A consumer with `inject=(NOTES,)` calls `ctx.require(NOTES)`. A missing
required service raises. `ctx.get(NOTES, strict=False)` is appropriate
only for a supported absent mode. Hold the resolved service in business
logic rather than repeatedly looking it up through Context. A nested
`ctx.inject([DEPENDENCY], mount)` owns integrations with a service that
can come and go.

## Register and dispatch events

`EventKey[T]` uses object identity. Creating a new key with the same log
name does not subscribe to an existing key. Import the public constant.
`ctx.on` and `ctx.once` return idempotent release callbacks and are
removed with their fiber. Listeners may be synchronous or async.

| Dispatch | Behavior |
|---|---|
| `await ctx.emit(key, payload)` | Await listeners in order, ignore results, propagate the first failure |
| `await ctx.parallel(key, payload)` | Run independent observers concurrently and report failures through an exception group |
| `await ctx.serial(key, payload)` or `await ctx.bail(...)` | Return the first result other than `None` and `False` |
| `await ctx.chain(key, value, ...)` | Pass each result as the next listener's first argument |
| `await ctx.waterfall(key, ..., next=operation)` | Run ordered middleware that can delegate to or stop the next callable |

Default matching is in the publishing scope. An ancestor listener marked
`descendants=True` can receive child-scope dispatch. `global_=True`
bypasses context filters within the matched scopes. `prepend=True`
changes ordering, so use it only for a
contract with an intentional priority. Raw `internal/` events belong to
XCore. Do not use them as XBot business hooks.

For reusable logic use `EventEmitter` for publication, `EventDispatch`
when an owner also needs to intercept, or `EventQuery` for a first-answer
query. Those protocols avoid handing a service the entire Context. XBot's
[context and cache guide](context-and-cache.md) lists dispatch order and
the model effects of each extension point.

## Close and unwind

Register `ctx.pre_stop` to drain active work before stopping, and
`ctx.dispose` immediately after acquiring a closeable resource.
`ctx.effect` owns installations that return a cleanup function.
The fiber owns `ctx.on`, `ctx.provide`, and standard Tool or command
registrations made during activation. For dynamic registrations outside
activation pass the owner explicitly. A lifecycle test should close the
scope and prove that its listeners, registrations and resources are gone.

Use XBot's [Persistence service](session-trace.md) for business data and
the session writer lease. XCore fiber ownership handles resources and
in-memory service values independently of persisted domain records.
