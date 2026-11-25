# Background jobs

Jobs owns the thread registry for background execution, cancellation, waiting and job queries. It provides `JOBS` (`JobsPort`) and depends on commands and the Agent loop engine. Registry tasks, runners, completion waiters and retained job results are runtime state. `JobView` is the live public query result. A shared session can supply a scoped journal for saved transitions.

Job owners register their own runners using the `JOBS` service. It emits `JOB_UPDATED` and `JOB_COMPLETED`; the plugin also sends completion to the loop inbox without waking a new turn and publishes client runtime events. The `/jobs` command lists or stops jobs, and the HTTP router provides list and stop operations. It contributes no Agent tool or prompt itself.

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

## Shared session history

In the `main` thread of a shared data root with `job-history`, `/jobs history`
lists active checkpoints and the latest 50 saved terminal jobs. Use `/jobs history
<id> [offset]` to see a saved exit code and page through available shell output.
The output is verified against its stored SHA-256 before display. Use
`xbot session upgrade --data-dir PATH` to enable the feature in an older shared
root. The upgrade preserves existing records.

The Agent can discover `job_history` in the `planning` family for this
shared thread. Omit `id` to list saved outcomes, or provide `id` and an
optional byte `offset` to read verified output. The terminal command can
inspect the same data while a turn is running.

Opening the thread after interruption records whether each unfinished job was
still queued or had started. A started job with no terminal record has an
unknown outcome. Runtime owners retain control of their live processes.
History can be used after switching runtimes and never restarts a command.
