# Usage accounting

## Plugin contract

### Loading and configuration

Tree `usage` mounts a process archive using `PERSISTENCE` and a thread `USAGE` service, including child threads. It has no feature-specific config fields.

### Public surfaces and ownership

`usage.api.service.USAGE` returns a `UsageSnapshot` and accepts normalized `RequestObservation` and `UsageDelta`. The live thread and process archive answer `COLLECT_USAGE` for live and inactive scopes respectively.

### Events and failure behavior

The thread observes `Events.MODEL_RESPONSE_OBSERVED` and `AUXILIARY_USAGE_OBSERVED`. After the usage write, it emits `RUNTIME_EVENT` carrying `UsageUpdated` for clients.

### Model context and cache

Normal and auxiliary requests contribute usage observations, without editing requests. Use the primary exchange to compare cache hits. Cumulative counters also include auxiliary work.

### State and lifecycle

The usage owner binds its own archive and reconstructs the live snapshot on mount. A fork starts with its own usage counters. The source thread keeps its measurements.

### Verification

Run `usage/tests/test_usage.py` for aggregation and `test_todo_and_usage_survive_http_close_resume` for persisted usage after reopening.

Records model usage per thread, publishes `UsageUpdated`, and exposes `UsagePort` via the `USAGE` service key. The live service needs its archive, thread identity, writer lease and thread repository. It has no plugin-specific configuration. The bounded snapshot stores cumulative counters and the latest turn observation together. Consumers call `snapshot()` or await `record(observation, usage)`. It contributes no tools, commands, or prompt text.

Usage acknowledges its storage domain during session fork and starts the fork's usage at zero.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Usage comes from provider observations and the saved conversation. Select
thinking effort and token budgets in the LLM catalog. The usage plugin has no
sampling, token-limit, or cache settings.

```yaml
plugins:
- id: usage
  disabled: false
```
