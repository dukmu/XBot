# Thread task list

## Plugin contract

### Loading and configuration

Tree `todolist` is optional in Agent/server profiles. `TaskConfig` defaults to 50 active tasks and a stale reminder after three turns.

### Public surfaces and ownership

`GET_TODOS` and `GET_COMPLETED_TODOS` expose active and paged completed data. The `planning` tools and `/tasks` operate on the same task owner.

### Events and failure behavior

Mutations persist before publishing `TaskChanged`. `TURN_START` updates stale-reminder state; `HISTORY_CHANGED` can restate unfinished tasks after committed compaction.

### Model context and cache

Stale and compaction reminders enter the inbox as attributed `NEXT_STEP` inputs with `wake=False`. State is not serialized into the system prefix on every request. Search returns grouped tools inline without changing the base schemas.

### State and lifecycle

Task rows, dependency edges and counters belong to the thread. Active work is capped separately from completed history. Storage reads completed rows in cursor-bounded pages.

### Verification

Use `todolist/tests/test_todolist.py` for dependencies, history pagination, and once-per-trigger reminders after compaction and resume.

The todolist plugin owns task rows, dependency edges, counters and reminder state. The `planning` group exposes `todo` with `add`, `get`, `update`, `list`, `remove`, `depends` and `stats`. List returns active `tasks` and blocking `edges`. Starting or completing a task requires its prerequisites to be complete. In the terminal, `/tasks` shows active tasks and blockers. Reminders and compaction may add runtime notices to prompts. Defaults are `max_tasks: 50`, `max_subject_chars: 500`, `max_description_chars: 2000`, `max_active_form_chars: 200`, `reminder_after_turns: 3` and `verification_nudge: true`.

`max_tasks` limits pending and in-progress tasks. Completing a task frees a slot. Reopening a completed task requires a free slot and must satisfy dependency constraints. Completed tasks and their full details remain in SQL and can be read with `todo(action="get", id=...)`. Use `todo(action="list", completed=true, after=0, limit=100)` to read completed history in creation order. Pass `next_after` as `after` for the next page. Limits are 1–400, and pages can be traversed without a total-history cap.

Dispatch `GET_TODOS` with `EmptyRequest()` to read the active `TaskList`; `TaskChanged` and the existing HTTP todos endpoint use the same active view. `tasks` contains only pending and in-progress tasks, `completed_count` counts completed tasks, and `edges` describes dependencies of active tasks. `completed_prerequisites` identifies completed prerequisites referenced by those edges without retaining their full task contents. The model does not include historical completed tasks in the snapshot.

The common HTTP operation `task.board` accepts `session_id` and `thread_id` and returns the same active board as `todo` with `action=list`. Dispatch `GET_COMPLETED_TODOS` with `CompletedTasksRequest(after=0, limit=100)` to read completed tasks, or GET `/sessions/{session_id}/threads/{thread_id}/todos/completed?after=0&limit=100`. The page's `next_after` is the cursor for the next page, or null at the end. Tasks use stable string IDs and can be created with an explicit ID. A full last page may yield a cursor followed by an empty page.

Tasks and edges are copied with the session's consistent database snapshot during fork. Todo validates cycles, missing dependencies and active transitions in its own short transactions; a rejected update does not change the stored graph. Persistence owns the database worker and physical I/O.


The owner maintains active and completed counts in the same transaction as each task change. Active snapshots and completed pages use the status and dependency indexes. An unsupported counter schema fails explicitly and is not migrated automatically.

Each mutation checks the expected board revision inside the same database
transaction that updates tasks and counters. Create and update read only the
fields and rows they need before writing. The owner publishes the active
board after persistence succeeds.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`max_tasks` limits tasks. The three character limits apply to subjects,
descriptions, and active forms. `reminder_after_turns` sets reminder
cadence and `verification_nudge` enables the verification prompt.

```yaml
plugins:
- id: todolist
  config:
    max_tasks: 50
    max_subject_chars: 500
    max_description_chars: 2000
    max_active_form_chars: 200
    reminder_after_turns: 3
    verification_nudge: true
```
