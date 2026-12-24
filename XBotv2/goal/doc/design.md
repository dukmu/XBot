# Goal

## Plugin contract

### Loading and configuration

Tree `goal` is optional and its thread facet supports eligible child roles. Goal level settings such as round limits belong to the requested goal record, independently of the plugin-tree toggle.

### Public surfaces and ownership

`goal` exposes its own service, the `goal` tool and the owner human command. Goal records hold the objective, phase, checkpoint and bounded progress state.

### Events and failure behavior

Listens to `ON_TURN_INPUT`, `TURN_END`, `JOB_COMPLETED`, `HISTORY_CHANGED` and session lifecycle hooks. Persists the state before publishing `GoalChanged` as a runtime event.

### Model context and cache

While a human goal turn is armed, `CONTEXT_COMPONENTS_BUILT` uses
`context.append("goal", text)` to record a changed objective once. After a
compaction commit in an armed goal thread, the next context build restates the
current objective, identity and saved progress. Disarming withdraws the
reminder on the next context build. Autonomous progress uses explicit inbox
delivery and can wake another turn. Evaluator calls have distinct auxiliary
usage.

### State and lifecycle

Goal's row is thread-owned, with bounded checkpoint data. Wake tasks are live state. Reopen disarms stale autonomous scheduling. Shutdown cancels pending evaluator work.

### Verification

Use `goal/tests/test_goal.py` for cancellation, retries and checkpoint behavior. Verify automatic turns through the live event stream in `tests/integration/test_http_transport.py`.

An optional objective owned by the current conversation thread. Use `/goal start <objective>` to save and arm it, then send the first work instruction in chat. The shorthand `/goal <objective>` starts an initial turn immediately. Use `/goal status`, `/goal pause [reason]`, `/goal resume`, `/goal complete [reason]`, and `/goal clear` to control it. Reopening a thread restores the objective and checkpoint with continuation disarmed.

Use `/goal start --rounds N <objective>` to cap the total rounds. The goal pauses after round N even when its last turn records a new checkpoint. `/goal resume --rounds N` can authorize a higher total. Without a round limit, continuation still depends on new checkpoints. If a turn finishes without one, use `/goal resume` to start another round when idle. The command refuses to duplicate running or queued goal work.

An Agent step or tool-call limit pauses the goal, preserving its checkpoint and next action. The runtime saves the final progress reply from that turn. `/goal status` shows the reason and the applicable resume command. Cancelling the current goal turn also records a pause.

An execution error on a goal-owned turn blocks that goal and preserves its progress. Provider failures show a category alongside the live runtime error. Inspect recorded tool output in the transcript and verify workspace effects before resuming. The resumed Agent receives the saved next action and a reminder to check earlier effects before repeating changes.

The model uses `goal` to start, inspect, checkpoint, pause, block, or complete a goal. Starting requires explicit user authorization. Starting through the tool cannot replace an active goal or trigger another turn by itself. A checkpoint needs the current goal ID and revision, new `progress`, and one `next_action`. A successful round can schedule one continuation for that checkpoint. Running background jobs defer an eligible continuation until completion. The continuation carries the objective, progress, and next action in a runtime input. A human turn with an armed goal receives an attributed note after the conversation history. The note is scoped to the request, so a phase change leaves the existing system and history prefix intact; compaction restates the active goal with its current identity and saved progress when an earlier reminder was summarized away.

`api/models.py` defines the states, usage stats, and snapshot. The `goal` namespace stores the snapshot, usage baseline, and the last dispatched revision. An interruption, error, or scope close disarms the running instance. Stats account for goal rounds, tool calls, and model usage.

Goal owns its schema through the thread-scoped storage API. Scheduling
authority and dispatch reservations belong to the running instance. Opening
the thread restores status and waits for an explicit `/goal resume`.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Goal state is managed through the `goal` tool and human command. This
plugin exposes no config keys. The declaration below controls whether it
loads.

```yaml
plugins:
- id: goal
  disabled: false
```
