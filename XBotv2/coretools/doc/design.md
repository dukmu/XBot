# `coretools`

## Plugin contract

### Loading and configuration

Tree `coretools` mounts a child-compatible thread facet with Tools and workspace capabilities. The bundled `shell_max_timeout_seconds` is 120. The owning Config validates execution limits.

### Public surfaces and ownership

Registers the shared `read`, `search`, `edit`, `path` and foreground `shell` tools. Jobs owns background shell tools. Tool handlers invoke selected workspace capabilities after authorization.

### Events and failure behavior

CoreTools queries typed executor selection hooks in its API. Sandbox can answer them and enforce limits. Failure yields a normal Tool outcome. Missing optional executors use the composed core capability.

### Model context and cache

Default CoreTools schemas appear in the initial request if the role permits them. Actions append Tool results. Artifact-backed large outputs use the same history shape. There is no per-request CoreTools policy prose injection.

### State and lifecycle

Filesystem contents belong to the workspace. Shell handles live for one invocation and timeout drains termination. Tool output artifacts belong to AgentLoop's archive and artifact owner.

### Verification

Use `coretools/tests/test_builtin_filesystem.py` and `test_shell_timeout.py` for bounded reads and cleanup, and verify correct executor selection with the sandbox enabled.

The Agent-profile `coretools` component registers filesystem and shell Tools
through the shared Tool registry. Large-text externalization is owned by the
separate `content_cache` component.

CoreTools requires the Tool registry, thread artifacts, and workspace path.
It registers `read`, `edit`, `path`, `search`, and foreground `shell`.
An installed Sandbox subscribes to the executor selection hooks and supplies
the thread's configured process and filesystem executor. Jobs owns
`start_shell` in `shell_jobs`. Use `job` to inspect and control background work.

The default Agent receives these tools directly. `discover_tools` loads
task-board operations from `planning`, explicit access requests from
`access`, and archive, caption and compaction operations from `session`.
Use exact names separated by spaces or commas in one `query` to
receive their schemas in query order in the result. On portable routes,
invoke the selected function with `call_tool(name, arguments)`. The owning plugin applies its authorization checks
when the tool runs.

`read(path, mode="auto", ...)` reads text files and lists directories within
the same configured bounds as the explicit `utf8` and `list` modes. The tool
also supports binary metadata, file information (`stat`), and model-visible
media (`media`). Binary mode reports the file size and includes a reference
for an already managed artifact. Media input accepts exactly one of `path`,
`url`, or `data`.
URL reads require authorization through the thread's
`coretools/check-network-access` Hook. The Hook runs before the initial
request and each redirect, and a denial takes precedence. Sandbox can
contribute its network decision through this Hook.
`edit` supports `write`, exact-text `replace`, and unified-diff `patch`.
When `mode` is omitted, use `content` for write, `old_text` and `new_text`
for replace, or `patch` for a unified diff. Use fields for one operation.
A `patch` carries one file. Both of its `---`/`+++` headers must name the
target file: a bare name, an `a/`/`b/` prefix, or a longer path prefix are
all accepted because only the final segment is compared. `/dev/null` marks a
create or delete. A header naming a different file returns
`patch_path_mismatch` and reports the offending header with the accepted form.
`path` supports `move`, `copy`, `delete`, and `mkdir`. `search` supports
content and filename search.

`edit` in `write` mode checks the content version last observed by the thread.
If another writer changed the file, the whole-file write returns
`content_changed`. Read the current file and revise the edit before retrying.
Metadata from `read(mode="stat")` leaves the content version unchanged.
Replace and patch validate their expected text against the current file.
The warning on a fresh `read`
appears above the returned text and its line numbers. A successful deletion
or move records that an observed source path is absent. A read that confirms
an observed file is missing also records its absence, so the next write can
recreate it and detect a concurrent creation. The worker checks the file
again immediately before publishing any changed text.

With `replace`, the old text must match. Ambiguous replacement fails unless
`replace_all=True`. Filesystem access remains subject to the sandbox.

The `shell` Tool runs a foreground command in the workspace. Its timeout is
positive and capped by `shell_max_timeout_seconds`. It returns up to 8,000 bytes
directly. Longer output is saved as an artifact with a bounded preview.
The timeout kills and reaps the process group and returns partial output.

Discover `start_shell` to run a background command through Jobs. A background
timeout of zero leaves the runtime unbounded until the job is cancelled or
the thread closes. Use `job` to check the exit code or page through captured
output. Output offsets count original bytes.

Both tools can request `sandbox_permissions="require_escalated"` with a
justification. The Tool registry requires an approval-capable guard before
the call can execute outside the configured sandbox.

## Configuration and workspace extensions

`CoreToolsConfig` defaults to `shell_max_timeout_seconds=120`,
`tool_timeout_seconds=60`, no per-tool timeout overrides, all tools enabled,
and empty hook and workspace Tool lists. Hooks use `HookConfig(stage, target)`;
workspace Tools use `WorkspaceToolConfig(target)`. A target uses
`source:export` syntax. Hook
targets may name an importable module or a script under `.xbot/hooks/`;
workspace Tool targets must stay under `.xbot/tools/` and export one `Tool` or
a sequence of `Tool` values. These declarations are loaded at application
composition time. Hook event payloads are producer-owned typed values; consult
the event definition for the selected stage rather than assuming a universal
context dictionary.

Workspace `stage` names such as `before/tool-call` resolve to the declared
AgentLoop event keys. Use `after/tool-call` to transform an execution before
it enters history. Use `tool/message-observed` to observe the stored message.
Every listener receives that event, including when an earlier hook transformed
the execution.

There is no `ToolResultCacheHook`, `AFTER_TOOLS` result-cache contract, or
`tool_results` configuration here. Oversized accepted user input and Tool
execution output are externalized by `content_cache` using configured policy
and the artifact store.

## Boundaries

- Tool calls use the standard registry, guard, and execution path.
- Filesystem and process capabilities are bounded by `sandbox`; permissions
  adds allow/deny and approval decisions but does not replace sandbox policy.
- Background shell jobs belong to the active session and are not durable
  history.
- See [permissions](../../permissions/README.md) and [sandbox](../../sandbox/README.md) for their contracts. Physical filesystem operations and the sandbox worker entry point are exposed by `core.api.filesystem`; coretools owns the tool-to-operation mapping in `coretools.api.filesystem`.

For example, an Agent can call `read` with `{"path":"README.md"}` or `shell` with `{"command":"git status"}` through the normal Tool registry and guards.

`read` resolves managed `artifact:<id>` paths using the active thread's artifact store. Permission
path scopes and sandbox checks use the same current physical target as the
read itself; a logical ref cannot gain workspace-path authorization and then
silently read a different data/cache target. The handler resolves the artifact for the operation through the ordinary registry, guards, and filesystem executor.

Background shell startup explicitly takes independent use rights for the
current request's exposed paths. Commands are opaque and remain unchanged, so
this transfer conservatively covers those request paths. The runner keeps the
rights until process completion/reaping and releases them on terminal failure
or cancellation, including cancellation before its coroutine starts. The job
spec/result and completion notifications contain no resource leases.

Immutable managed reads do not populate the workspace edit-version observation
map. Their identity and read-only roots own integrity/lifetime, so evicted cache
paths do not accumulate as stale optimistic-edit metadata.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`shell_max_timeout_seconds` caps the requested foreground shell deadline.
`tool_timeout_seconds` provides the normal tool deadline and `tool_timeouts`
overrides it by tool name. These configuration values are positive seconds.
`enabled_tools` selects the core tool set. `hooks` and `workspace_tools`
declare workspace code explicitly. See the workspace extension contract in
this document before pointing either list at a Python module.

```yaml
plugins:
- id: coretools
  config:
    shell_max_timeout_seconds: 120
    tool_timeout_seconds: 60
    tool_timeouts: {}
    hooks: []
    enabled_tools:
      kind: all
    workspace_tools: []
```
