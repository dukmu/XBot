# Background jobs

## Plugin contract

### Loading and configuration

Tree `jobs` mounts process registry and child-compatible thread endpoints in Agent/server profiles. Configure `completed_limit` (100) and `completed_bytes` (8 MiB) at process startup.

### Public surfaces and ownership

`JOBS` in `api/contracts.py` binds runners to their owner thread. Jobs provides `start_shell` in the `shell_jobs` group, the `job` tool, list and stop operations, and `/jobs` when Commands mounts.

### Events and failure behavior

The registry awaits `JOB_UPDATED` and `JOB_COMPLETED` in the owner scope. The handler publishes job status to the client and submits one completion notice to AgentLoop.

### Model context and cache

Completion adds one attributed `RuntimeInput` keyed by the job ID. An ongoing turn reads it at the next step. An idle thread starts a turn to read it. The notice stays in conversation history after consumption. Job progress is a client event. Tool discovery can change the model schema set.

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
`ready`, `timeout`, or `steered`. Pending steer inputs interrupt a wait;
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

## Agent tools and thread history

`start_shell` launches a background command and returns its job ID. The
`job` tool can then list live jobs, inspect one job, wait, cancel, or read
captured shell output. Use `kind="shell"` to filter shell jobs when listing
or waiting. A wait reports ready and pending jobs. Use `poll=true` for an
immediate check, a positive `timeout_seconds` for a bounded wait, or omit
the timeout for an unlimited wait. Zero seconds also means unlimited. A
wait ending early leaves the job running.

Use `job(action="read", id=..., cursor=0, max_bytes=8000)` to read the
combined output of a retained shell job, including output from a failed
command. Pass `next_cursor` back as `cursor` until `eof` is true.

The `history` action lists the latest 20 saved jobs in the current thread.
Pass `id` and a byte `cursor` to inspect the saved exit code and page through
captured shell output. Use the returned next byte offset to continue. The
terminal equivalents are `/jobs history` and `/jobs history <id> [offset]`.
They can inspect the same data while a turn is running.

After interruption, the last saved transition shows whether a job was queued
or running. A running job without a saved terminal state has an unknown
outcome. Check workspace evidence before retrying the command.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`completed_limit` caps the number of retained completed jobs and
`completed_bytes` caps their retained bytes. Running jobs retain their own
execution state. Configure the shell's maximum timeout under `coretools`.

```yaml
plugins:
- id: jobs
  config:
    completed_limit: 100
    completed_bytes: 8388608
```
