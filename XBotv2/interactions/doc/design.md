# Interactions

## Plugin contract

### Loading and configuration

Tree `interactions` mounts a child-compatible thread service and carrier integration. Interactive scopes expose `ask_user`. The feature has no independent settings schema.

### Public surfaces and ownership

`INTERACTIONS` and `CLIENT_EVENTS` expose typed questions, request waiters and decision receipts. Clients answer through the requesting thread's interaction route.

### Events and failure behavior

Tracks router boundaries with `TURN_START`, `TURN_END` and `ON_STOP_FAILURE`. `COLLECT_PENDING_INTERACTIONS` supplies the live reconnect snapshot. Close and expiry resolve waits.

### Model context and cache

Pending approvals and questions appear in client views. Model-visible actions reflect their answers through the owning Tool result. UI diagnostics do not mutate model history or warm prefixes.

### State and lifecycle

Futures and pending receipts live in the requesting thread. Replay and reconnect use live projection state. Shutdown drains and cancels waiters.

### Verification

Use `interactions/tests/test_runtime_events.py` and the real TUI questions and approval tests for timeout, reconnect and resolution.

Interactions owns live user-input requests, typed resolutions, and client notices. The thread-scoped service holds pending Futures and cancels them on session close; pending requests are runtime state, not persisted answers. It depends on the tool registry and session launch context, supplies `interactions` and `client_events`, and registers the user-input route with the client event router. It has no plugin configuration or slash commands.

The `notify_user` tool returns a non-blocking progress message in its tool output; it is not the final assistant response. `ask_user` is registered in interactive sessions. Omit `options` for an open-ended question, or provide suggestions. In the TUI the user can select a suggestion, write their own answer, submit an empty answer, or skip with Esc. An empty answer is recorded as `answered` with `answer: ""`. Skipping is recorded as `cancelled` and releases the waiting tool so the turn can continue. HTTP clients skip through the existing user-input endpoint with `skip: true`.

Permission approval has its own owner. Requests and recorded results are published through the client event path; a timeout resolves the Future, and a request without a live sink and without a timeout returns an unsupported cancellation rather than waiting indefinitely.

```python
from XBotv2.interactions.api.contracts import INTERACTIONS
from XBotv2.interactions.api.models import UserInputOption

answer = await ctx.require(INTERACTIONS).request_user_input(
    "Continue?", options=(UserInputOption(label="Yes", description="Continue"),
                          UserInputOption(label="No", description="Stop")),
    timeout_seconds=60,
)
```

Clients respond through `/sessions/{session_id}/threads/{thread_id}/interactions/user-input`. Shared models and service contracts live in `api`; waiters, registration, routing and tools live in `impl`.

When the shared `main` thread supplies an interaction journal, the router
records requests before presenting them and persists accepted client replies
before releasing the live waiter. `/recover-interactions` shows waiting
requests and up to 50 recent outcomes. The common record contains the interaction
ID, subject tool and state. The live interaction owners retain the payloads and
enforce permissions. After a crash, reopening closes unanswered requests as
interrupted, and the user can issue fresh instructions from the transcript.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

The runtime opens typed interaction requests through the interaction service.
Clients answer through the owning request's route. Approval mode and model
route are configured in `permissions.review`.

```yaml
plugins:
- id: interactions
  disabled: false
```
