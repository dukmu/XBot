# Background jobs

## Plugin contract

### Loading and configuration

Tree `jobs` mounts process registry and child-compatible thread endpoints in Agent/server profiles. Configure `completed_limit` (100) and `completed_bytes` (8 MiB) at process startup.

### Public surfaces and ownership

`JOBS` in `api/contracts.py` binds runners to their owner thread. Jobs provides the `shell_jobs` tools, list and stop operations, and `/jobs` when Commands mounts.

### Events and failure behavior

The registry awaits `JOB_UPDATED` and `JOB_COMPLETED` in the owner scope. The handler sends the latter to the active client's event stream and submits one passive completion to AgentLoop.

### Model context and cache

Completion is a bounded attributed `RuntimeInput` submitted to `NEXT_STEP` with `wake=False`. The prior history can retain it without repeated injection. Job progress is a client event. Possible Tool discovery changes the model schema set.

### State and lifecycle

The live registry keeps active handles and an LRU of lightweight completed values. Owner histories and large output stay in persistence and artifacts. Active jobs can defer idle unloading. Shutdown drains or cancels processes.

### Verification

Use `jobs/tests/test_wait_integration.py` for wait and steering, and `jobs/tests/test_background_tasks.py` for LRU limits, completion and restart recovery.

Jobs owns the thread registry for background execution, cancellation, waiting and queries. It provides `JOBS` (`JobsPort`). Registry tasks, runners and completion waiters live in the runtime. Jobs stores lifecycle records under the thread's write lease. `JobView` describes live jobs.

Job owners register their runners using the `JOBS` service. It emits `JOB_UPDATED` and `JOB_COMPLETED`. The plugin sends completion to the loop inbox without waking a new turn and publishes client runtime events. It contributes Agent tools and HTTP list and stop operations. The optional Commands plugin makes `/jobs` available.

Active jobs remain available for their lifetime. The process-wide registry uses
`completed_limit` (default 100) and `completed_bytes` (default 8 MiB) for its
completed-job LRU. These defaults are starting values pending workload
measurement. A wait temporarily pins its targets and can exceed either budget; an evicted
job is no longer available for lookup. A wait defaults to any target, captures
the current active set when its target list is empty, and reports `empty`,
`ready`, `timeout`, or `steered`. Pending next-step inputs interrupt a wait;
completion notices for its own targets do not. Cancelling a wait leaves its
targets running. The live registry starts empty after shutdown.
Completed jobs retain only a bounded label and their owner-provided lightweight
result summary or references. Each non-null result implements `retained_bytes()`
to estimate all memory it retains; owners must include referenced metadata and
store large contents as artifacts. The registry charges identity, label, state,
full error strings and fixed per-entry bookkeeping separately. This is a
conservative estimate, not an exact measurement of allocator overhead; artifact
file sizes are not resident memory. Invalid result estimates fail the job.
Set the two values under the `jobs` entry in the global `config/plugins.yaml`;
they take effect when the process starts and are shared by all sessions. A
workspace, session or thread override that differs from the running process
budget fails at thread mount instead of silently changing or ignoring it.

```python
from XBotv2.jobs.api.contracts import JOBS

jobs = ctx.require(JOBS)
active = jobs.list(kind="shell", status="running")
```

A runner may raise `JobExecutionError` with a lightweight terminal result.
`FailedRunning` retains that result for explicit owner reads. Shell uses it
for its output artifact reference and exit code, including timeout output;
completion notices and job summaries still carry no output body.

## Thread history

Use `/jobs history` to list the latest 20 saved jobs in the current thread.
Use `/jobs history <id> [offset]` to view the exit code and page through
captured shell output. Output is read using its scoped artifact reference.

The Agent can discover `job_history` in the `planning` family. Omit `id`
to list saved jobs, or provide `id` and a byte `offset` to read output.
The terminal command can inspect the same data while a turn is running.

After interruption, the last saved transition shows whether a job was queued
or running. A running job without a saved terminal state has an unknown
outcome. Reviewing history does not restart a command.
