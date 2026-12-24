# Conversation compaction

## Plugin contract

### Loading and configuration

Tree `compact` is optional and thread scoped. `CompactConfig` enables automatic compaction at 0.8, prefers to keep four recent turns, and applies no extra output reservation by default.

### Public surfaces and ownership

The `compact` Tool schedules compaction at a build boundary. `/compact` runs the idle operation. The owner reuses the context compiler for summarization.

AgentLoop records the beginning of each turn. Compaction prefers to retain
the configured number of whole turns. If the provider's measured input
exceeds the trigger by more than the preferred prefix covers, the cut advances
to the next sufficient whole turn. If that would exclude all history, it
keeps the newest turn and summarizes older turns. Within a single long turn,
it keeps the latest complete tool group and summarizes earlier work. Parallel
calls and their results stay together. Steering never creates a turn. Manual,
automatic and overflow requests use the same safe boundaries. Without a safe
cut, no summary is requested and the reason is logged.

On resume, the first request checks the last main-model measurement collected
from the thread's usage snapshot. Rewriting history clears this measurement
while preserving cumulative usage. The summary request can reuse a prefix
that the same model measured within budget even if the local estimate is higher.

The idle command reports how many messages were replaced, the summary length and the token usage returned by the provider for that summary request. On a reopened thread, it can reuse the leading system message and tool schemas from the last committed model request on the same route. Cache reads depend on the provider and are reported from its response.

### Events and failure behavior

`BEFORE_CONTEXT_BUILD` and `MODEL_REQUEST_READY` handle scheduled and threshold work. `PRE_COMPACT` can intercept; `POST_COMPACT` and `HISTORY_CHANGED` follow commit. One provider-classified overflow retry is allowed.

Runtime logs correlate attempts, model starts, and terminal outcomes by
`compaction_id`, session, and thread. The history transaction commits the
replacement and its terminal marker together. Provider, selection, and
commit failures close the attempt and clear the client status. A compaction
changes the working set while the TUI keeps the current transcript viewport.

### Model context and cache

The summary request reuses the active route's observed system prompt and tool
schemas when available. It reuses compiled history up to a complete turn or
tool boundary and appends the summary instruction. Usage records the summary
call's cache reads and writes. After the summary is committed, normal requests
use the new working set.

### State and lifecycle

A revision-checked selection commits a new working set. The append-only transcript remains readable. Temporary requests and selection state release their resources when compacting or stopping.

### Verification

Use `tests/core/test_compact.py` for limit handling, cancellation, bounded overflow retry, and conversation continuity. Measure across the rewrite boundary separately.

Compact replaces a selected history prefix with a summary while retaining recent turns. The transaction and earlier trajectory remain durable; the service holds only transient selection and task state. It depends on the tool and command registries, model, loop state, usage, artifacts, and the injected context compiler. Summary requests reuse that compiler.

On reopen the terminal displays the active compaction summary below the
saved conversation. The history endpoint reads its preview from the existing
working-set head. It uses the same message identity as the live completion
and the same bounded body reader as other archived transcript blocks.

The plugin observes context-build, model-request-ready, model-request-error, model-response-observed and turn-end events. It emits before/after compact hooks and started/completed/failed runtime events. The `compact` Agent tool schedules compaction at the next context build; the human `/compact` command runs it immediately while idle. Neither path synthesizes a tool call. A provider-classified context overflow can trigger a bounded retry.

The bundled `xcore.yaml` sets `trigger_ratio: 0.8` and prefers to keep four recent
turns. Before each request, the trigger checks the last input count confirmed
by the active provider. With `output_reservation: null`, the trigger is 80%
of the configured window. Stating a reservation can lower that threshold.
For OpenCode Go's default preset the trigger is 384,000 measured input tokens.
The summary request uses its own model's context and output budget.

While below the configured window, a failed automatic summary leaves the
original request usable. The same prefix can be tried again next turn.
If the last measured input reaches the configured window and no summary
can be committed, the turn ends with `context_exhausted` before another
main-model request. The user can repair the route, run `/compact` while
idle and send a follow-up, or select a larger window. No automatic replay
of a user input or completed tool is performed. A confirmed context overflow
before the model starts emitting output can trigger one compaction and retry,
including when threshold compaction is off. The model adapters preserve the
overflow classification for HTTP errors and streaming failures. A request byte
limit or a response output-token limit has its own semantics.

If the summary request itself exceeds the model window, retry with large tool
result bodies omitted, starting with the newest results in the selected history.
The first retry omits the newest half of eligible results. The second can omit
the rest. Each retry retains the system prefix, tool schemas, call/result IDs,
and the final summary instruction. The original transcript and artifacts remain
available in the archive. A summary that still cannot fit leaves history intact.

`model_route: null` uses the active conversation route. A
`model_route: {provider: opencode-go, model: deepseek-v4.1-flash}` selects a fixed
summarizer. The conversation route still determines when to compact. The
summarizer's context and output budget bound the history segment sent for
summarization. The borrowed model client is released after the request.

For example, `/compact` starts manual compaction while idle, and the following plugin configuration sets the number of recent turns retained at application time:

```yaml
- id: compact
  name: compact
  config:
    keep_recent_turns: 6
```

`CompactionSelection` records the expected history revision and source IDs; the commit checks them before replacing history. `CompactionPlan` and lifecycle events are public contracts in `api`; selection, summarization and execution live in `impl`.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`automatic` controls threshold compaction. `trigger_ratio` applies to
the model's context window. Set `output_reservation` to also cap the input
threshold at the window minus that reservation. `keep_recent_turns` sets the preferred suffix and
`summary_max_chars` bounds the resulting summary. A null `model_route`
uses the active thread's model. Set `model_route` to a configured
`{provider, model}` pair to pin the compaction request.

```yaml
plugins:
- id: compact
  config:
    automatic: true
    model_route: null
    output_reservation: null
    trigger_ratio: 0.8
    keep_recent_turns: 4
    summary_max_chars: 8000
```

### Use an explicit catalog route


```yaml
plugins:
- id: compact
  config:
    model_route:
      provider: opencode-go
      model: deepseek-v4.1-flash
```
