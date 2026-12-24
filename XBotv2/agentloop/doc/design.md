# AgentLoop, context, and Tools

## Plugin contract

### Loading and configuration

Tree `agentloop` uses a process archive, session artifact-object scope and child-compatible thread engine in Agent/server profiles. The engine waits for model and scoped dependencies.

`default_delivery` controls input submissions that omit a delivery mode.
It can be set in user, workspace, or session configuration.

An idle thread starts a turn for any of the three modes. In a running thread:

- `steer` stops the active provider stream and admits the instruction in
  the current turn. Visible output is recorded. Unfinished tool calls are
  discarded and a Tool that is already executing can finish.
- `next-step` admits the input after the current model and Tool step finishes.
- `queue` admits the input at the start of a later turn.

The user can retarget a pending queue item before it is claimed. Once a
provider has reported usage, that measurement is retained when the stream is
interrupted. A cancelled provider stream can end before reporting token usage.

### Public surfaces and ownership

`AGENT_LOOP`, `INBOX`, `TOOLS`, `LOOP_STATE`, `CONTEXT_BUILDER` and `ARCHIVE` expose distinct owner capabilities. Clients use scoped operations; Tools pass through the shared registry and guards.

### Events and failure behavior

`agentloop.api.events.Events` defines intercepted and observed stages. Interception returns typed replacements or completion. Observer events such as `MODEL_REQUEST_READY` are awaited on the thread.

### Model context and cache

The compiler orders system components before canonical history and appends attributed notes after it. The engine builds ordered Tool schemas and estimates the transformed request. A changed working-set revision rebuilds the candidate.

### State and lifecycle

The thread owns indexed rollout and inbox records, execution IDs, artifact refs and a saved working set. The session stream is a bounded projection. Shutdown drains accepted work before releasing resources.

### Verification

Use `agentloop/tests/test_history_store.py` and `tests/core/test_agentloop_input_routing.py` for recovery and admission, and the [context guide](../../.agents/skills/xbot-plugin-development/references/context-and-cache.md) for request stability.

AgentLoop owns inbox admission, thread execution, tool registration and
dispatch, context compilation, the model working set and the conversation
archive. Its thread facet composes these services and constructs the Engine
after model selection and the required services are ready. Agents owns role
binding, Session owns owner scopes and identity, and Transports locate the
thread before invoking an owner API.

## Execution

`AGENT_LOOP`, `INBOX`, `TOOLS`, and `LOOP_STATE` are public service keys.
Contracts, stage events, execution records and output values live in
`api/`. Registers and dispatch follow one Tool path. Owners supply typed
arguments and outcomes, and their registered guards authorize execution.
The registry combines local Tool selection with the live parent Tool
ceiling for a child. Model-facing schema disclosure and runtime resolution
use the same registered entries. A Tool can receive a keyword-only
`ToolInvocation` carrying its canonical assistant message and Tool call IDs.

Tool registration belongs to an owning fiber. Late callbacks retain that
owner explicitly. Started synchronous I/O is awaited even during
cancellation. At close the thread rejects admissions, drains work, and
revokes live services before Session releases its storage ownership.

## Context hooks

`api/context.py` defines `CONTEXT_BUILDER`, component values and the
compiler contract. `api/context_events.py` declares typed build hooks.
AgentLoop creates the builder on the thread. Plugins contribute through
those hooks and their own lifecycle. The compiler is shared by normal
requests and compaction.

Keep stable instructions in prompt components. For changing state, call
`context.append("plugin.field", text)` from `CONTEXT_COMPONENTS_BUILT`.
The last value for each source in a build wins. The loop appends one
attributed `context_update` notice only when the value changes. Pass empty
text to withdraw a prior update. Skipping a source leaves history intact.
Updates stay in place across tool calls, retries and restarts. They neither
start turns nor wake an idle loop. After compaction a current value can be
emitted again if its previous record left the working history.

The model-facing base tools and optional catalog share the same role filter.
Discovery returns definitions in a tool result and leaves both sets stable.
See [LLM protocol mapping](../../llm/doc/design.md#tool-discovery-and-prompt-caching).
The request uses logical artifact references from the active thread, with
request-scoped pins for provider-facing data. The compiler validates the
unique references in a single storage read per candidate. A changed candidate releases
its own resources and gets its own token estimate. An unchanged request
retry can reuse its scope and estimate. Context display reports the
sources that contributed to the actual request.

## Durable records and recovery

AgentLoop declares its own storage schemas and uses scoped Persistence
transactions. Accepted input, execution state, message bodies, and
working-set changes have durable identity and ordering. An input retry
checks its request ID and fingerprint. A passive input waits for a
requested turn. A wakeful submission can start a later turn.
The pending-input view hides claimed records. Recovery publishes the view
again if an uncommitted input becomes editable. Durable consumption retains
its event and publishes a queue snapshot only when the pending view changes.

The archive holds the durable transcript and trajectory. Its ordered
indexes support bounded page reads across live and archived threads.
Compaction replaces the working set and retains the transcript. Reopen
loads the saved working set using its persisted positions.

AgentLoop appends a request header when the effective model selection or
ordered tool schemas change. It records changes to the leading system
message independently. Each request uses those latest events and reads
unchanged messages from ranges in the working-set revision at that point
in the log. Request-local additions and replacements are recorded at their
actual positions. Reopen reads the latest header and system events by byte
position from the same index used for replay.

Record and display previews serve different clients. The display API
fetches individual bodies or artifact ranges on demand. The archive
checks a thread's artifact references before returning a body. Tool
output and media retain logical refs in persisted data. Model request
assembly and provider adapters resolve and transfer the supported media.

Recovery uses execution and input records so the UI can distinguish an
unclaimed input, a completed action, and an interrupted execution with
an unknown result. It uses the last saved fact for the exact turn and
input. The live event window is a separate bounded projection.

See [Persistence](../../docs/persistence.md), [HTTP and SSE](../../docs/http-api.md),
and the [extension patterns](../../.agents/skills/xbot-plugin-development/references/extension-patterns.md)
for integrations.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

The Agent loop receives model, tool, and role settings through their
owning plugins. Use the `llm` catalog for generation budgets, `coretools` for
tool deadlines, and Agent definitions for role-specific execution limits.

```yaml
plugins:
- id: agentloop
  config:
    default_delivery: steer
```
