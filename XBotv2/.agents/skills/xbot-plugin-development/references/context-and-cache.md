# Context contributions and prompt-cache stability

## Choose the model-visible lifetime

| Need | Contract | Where it appears |
|---|---|---|
| Stable rules for an enabled capability | `InlinePromptComponent(stage, source, text)` or `FilePromptComponent(stage, source, logical_path, text)` | System message before conversation history |
| Changing state that must survive later steps | `context.append(source, text)` in `CONTEXT_COMPONENTS_BUILT` | An attributed runtime notice appended once per change |
| A fact that the model should receive once through normal conversation processing | `AGENT_LOOP.submit_input(InboxItem(target=…, input=RuntimeInput(source=…, event=…, content=…)), wake=…)` | Durable inbox, then attributed conversation record when consumed |
| An approval, warning, progress update, or diagnostic for the client | Owner interaction or runtime presentation event | Client event stream. This does not write a model message |
| A large result the model may need to inspect | Owner artifact referenced in a Tool result or runtime input | Bounded inline content plus a reference resolved and pinned for the request |

Use `InboxTarget.NEXT_STEP` and `wake=False` when an active run can fold in
a completion without starting work on an idle thread. Use `NEXT_TURN` and
`wake=True` only for workflows that own the decision to run again. Keep a
stable logical input ID if a producer can retry the same notification. Once
accepted, a runtime notice can stay in the canonical history and reusable
request prefix. Its presence in previous turns is no reason to inject it again.

Attribution identifies an owner. Model-facing text from tools, files and
users still has the trust level of its source. Put policies in the system
component and quote sourced facts as data. Keep secrets, raw environment
dumps and filesystem paths outside the effective access boundary out of both.

## Follow the real request order

1. AgentLoop synchronizes the working set and constructs
   `ContextBuildRequest(history, runtime_selection, user_identity, memory,
   runtime_paths, turn, resources)`. `Events.BEFORE_CONTEXT_BUILD` is an
   interceptor. Return `None` to let other interceptors run.
2. `CONTEXT_BUILD_INPUTS_READY` is an awaited observer phase, then
   `BUILD_CONTEXT` is the compiler's first-result dispatch. Ordinary plugins
   contribute through the component hook.
3. The compiler emits `CONTEXT_COMPONENTS_BUILT` with a per-build
   `BuiltContext.components` list. Append an owner-attributed component once
   for this build. The compiler pins referenced history artifacts in the
   request's `AsyncExitStack` before resolving them for the provider. Keep that
   resource scope if an interceptor replaces the input.
4. The compiler orders prompt components by `system_prefix`,
   `system_instructions`, `system_rules`, then `context_suffix`, retaining
   insertion order within a stage. **All four stages become one system
   message before history.** The name `context_suffix` does not move the
   component after conversation history. Use `context.append` for dynamic facts.
5. `Events.AFTER_CONTEXT_BUILD` can replace compiled messages.
   `Events.BEFORE_MODEL_REQUEST` can replace the `ModelRequest` and its
   read-only Tool schemas. `Events.MODEL_REQUEST_READY` observes the
   transformed candidate and its `estimated_input_tokens`. An observer
   such as Compact can change the working-set revision and trigger a
   rebuild, so candidates and actual model exchanges need not be 1:1.
6. `Events.MODEL_RESPONSE_OBSERVED` reports actual exchange usage. Auxiliary
   requests report through `AUXILIARY_USAGE_OBSERVED` and carry their own
   source. Use the primary exchange when evaluating the plugin's effect on a
   normal turn.

The API modules are `XBotv2.agentloop.api.context`, `.context_events`,
`.events` and `.contracts`. The tracked context compiler also reports the
component sources. A hook that throws can fail context preparation. Keep
lookup work bounded and pass mutable data only through the hook's documented
payload fields. Never cache the per-request list or exit stack on a service.

## Keep the reusable portion stable

- Register stable instructions from the same facet that registers the
  capability. Use a stable source, wording and component order. Timestamps,
  counters, request IDs, status and mutable rule summaries in any system
  stage can invalidate the prefix before the first history message.
- Use a stable, plugin-qualified key for each fact, for example
  `context.append("release.status", "Review complete")`. A new value appends
  one record. Empty text withdraws the fact. Omission leaves prior history in
  place. The last value per key in a build wins. Use the inbox for a new event
  that should wake an idle thread. Client-only progress needs neither.
- Group specialist tools with `Tool.disclosure_group`. The registry filters
  the full catalog by role and parent. `discover_tools` returns matching
  definitions inline. Portable models use `call_tool`, native adapters use
  provider search or references, and static routes receive all definitions.
  Register and guard the real tool once. Never grant permissions to the
  wrapper. Compare `request.tools` and `request.deferred_tools` separately.
- Avoid rewriting old messages in a request hook to remove a transient UI
  completion or repeat a reminder. Compaction, explicit history edits,
  role/model changes and capability changes are legitimate ways to shorten
  or replace the reusable prefix. Measure these separately.
- Size notes by the enabled context budget and delivery frequency. A bounded
  point read or current snapshot is sufficient for a state note. Keep long
  bodies in a paginated owner lookup or artifact. Omit a note if the same
  state is already present in the active history and no fresh state is owed.

## Prove the effect

Use the [installed example](first-plugin.md) for a reproducible request
comparison. Capture `MODEL_REQUEST_READY` for two ordinary turns and an
active change. Assert the identical `ProviderSystem` text and ordered
`ToolSchema` values across equivalent requests. Verify the injected note's
source, tail position and length, and confirm the hook and tools disappear
with the plugin disabled. Exercise a tool-discovery transition and compare
before and after it. Also compare `estimated_input_tokens` with the plugin
enabled and disabled on the same working set. These verify request structure.

For provider cache measurement, repeat the same model, endpoint, routing
configuration and workload. Compare serialized messages and Tool schemas
when an adapter merges roles or formats content differently. Keep raw prompt
text out of production logs. Record normalized per-exchange uncached input,
`cache_read` and `cache_create`, output and time to first delta when
available. XBot's display rate uses
`cache_read / (input + cache_read + cache_create)` when the denominator
is positive. `prompt_cache_write` is a separate provider-reported metric
and is not added again. A local estimate, mock, model with no usage fields,
or one cold request cannot measure provider cache behavior. Report cold and
warm samples separately, and compare token use as well as the ratio.

## Diagnose a recorded thread

From a source checkout, run `python -m scripts.request_prefix path/to/rollout.jsonl`.
Each line identifies one turn and model step. The first request is the baseline.
Later rows flag route, settings, tool schema and system changes, history edits,
compaction and changes to the ordering of existing message references. An empty
list means the recorded references were preserved and possibly extended.
Discovery alone should preserve both lists. Check `deferred_catalog` for registration or scope changes. Check unexpected
system changes for a plugin rebuilding its instructions with changing data.

The reader processes one batch at a time, never dereferences attachments and
prints only counters and fixed labels. Completed requests report normalized
usage. Failed or interrupted requests can lack usage. Changes describe the
logical request before provider serialization. The provider's cache counters
are the evidence for actual reuse.
