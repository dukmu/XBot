# Goal

An optional objective owned by the current conversation thread. Use `/goal start <objective>` to save and arm it, then send the first work instruction in chat. The shorthand `/goal <objective>` starts an initial turn immediately. Use `/goal status`, `/goal pause [reason]`, `/goal resume`, `/goal complete [reason]`, and `/goal clear` to control it. Reopening a thread restores the objective and checkpoint with continuation disarmed.

Use `/goal start --rounds N <objective>` to cap the total rounds. The goal pauses after round N even when its last turn records a new checkpoint. `/goal resume --rounds N` can authorize a higher total. Without a round limit, continuation still depends on new checkpoints.

An Agent step or tool-call limit pauses the goal, preserving its checkpoint and next action. The runtime saves the final progress reply from that turn. `/goal status` shows the reason and the applicable resume command. Cancelling the current goal turn also records a pause.

An execution error on a goal-owned turn blocks that goal and preserves its progress. Provider failures show a category alongside the live runtime error. In a shared main thread, use `/recover-tools` and `/changes` to inspect confirmed results before resuming. The resumed Agent receives the saved next action and a reminder to check earlier effects before repeating changes.

The Agent tools `create_goal`, `get_goal`, and `update_goal` use the current goal ID and revision. With `status="checkpoint"`, `update_goal` requires new `progress` and one `next_action`. A successful round can schedule one continuation for that checkpoint. A round without a new checkpoint leaves the next step to the user. Running background jobs defer an eligible continuation until completion. The continuation carries the objective, progress, and next action in a runtime input. Changes emit `GoalChanged` through the application runtime event.

`api/models.py` defines the states, usage stats, and snapshot. The `goal` namespace stores the snapshot, usage baseline, and the last dispatched revision. An interruption, error, or scope close disarms the running instance. Stats account for goal rounds, tool calls, and model usage.

On a shared data root with `goal-checkpoint`, both runtimes read and write the
goal, revision, phase, progress, next action, and counters through the shared
`main` thread. Scheduling authority and dispatch reservations belong to the
running instance. Opening the thread restores status and waits for an explicit
`/goal resume`. Use `xbot session upgrade --data-dir PATH` to enable the feature
on an older shared root.
