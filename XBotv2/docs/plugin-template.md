# Plugin design template

Keep one canonical design at `XBotv2/<owner>/doc/design.md` or
`doc/design.md` in an independent plugin. Use the headings below. Enter an
import, configuration value, ordering rule, limit, user-visible outcome, or
testable guarantee in every section. For a surface the plugin does not use,
explain the observable boundary. A client plugin can state that it consumes
replay frames and publishes no model input, for example. Keep long
configuration tables or implementation details in linked owner pages.

## Plugin contract

### Loading and configuration

Record the tree ID, module or `pip:` entry point, profile, optional flag and
mounted facets. Name the required service keys, exported keys and subagent
eligibility. Link the owning schema. Give one meaningful configuration
example and state its default, effective layer, validation failure, and
whether changing it takes effect in place or on remount.

### Public surfaces and ownership

List real service keys and imports, tool names and disclosure group,
slash command kind or HTTP operation when applicable. For delegated calls
state who enforces the parent ceiling and what the caller observes on
denial. Identify which owner is authoritative when the plugin uses
another service.

### Events and failure behavior

For each boundary people integrate with, give the public key and payload,
publisher and scope, dispatch primitive, timing relative to commit or
resource release, and what errors or returned values mean. Include any
deduplication, retry, replay or caller abort behavior. Distinguish the
internal event, client projection and model inbox if a fact flows to more
than one surface. Document mutable hook fields explicitly.

### Model context and cache

Name the hook and stage, stable source, inclusion condition, maximum
size or frequency, and position in the provider request. For inbox
inputs give target, wake behavior and deduplication semantics. Specify what
alters early system text, history, tool schema order or availability,
provider selection, and what only appends to an existing prefix. Explain
the disabled state. For an application-only plugin, identify the data
that stays in the client or service and any indirect effect on requests.

### State and lifecycle

Name durable records and their owner scope, keys or cursors,
transaction/lease boundaries, resume and fork behavior, and limits
on memory. Say which state is transient, what acquires and releases it,
and how partial activation or shutdown handles in-flight work.

### Verification

Name a command, test or sample that exercises registration and a real
entry point, with the expected outcome. Include a relevant failure or
disable case. If the plugin affects the model, show how to inspect the
final request composition and validate any claim about cache behavior.
A mock confirms stable request structure. Use provider-reported usage
to measure actual cache hits.

See the [owner index](plugins.md), the
[installed example](../.agents/skills/xbot-plugin-development/references/first-plugin.md)
and the [context and cache procedures](../.agents/skills/xbot-plugin-development/references/context-and-cache.md).
