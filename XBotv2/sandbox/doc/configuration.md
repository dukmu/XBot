# Sandbox: the execution ceiling

Tree id/import: `sandbox`, Agent profile. Composition lives in
`XBotv2/sandbox/impl/plugin.py`; policy and bubblewrap execution are in
`policy.py` and `bwrap.py`.

## Services and ownership

The thread facet requires paths, artifacts, thread identity, Tools, Settings,
variables, Sessions, Agent catalog and process-owned sandbox scratch. It
provides `SANDBOX` and registers a monotonic Tool guard. Commands and the
interactive approval tool mount through declared optional integrations.
`PLUGIN_CONFIG_CHANGED` refreshes effective policy and
`CONTEXT_COMPONENTS_BUILT` contributes the `system_prefix` component.

The sandbox denies access outside its configured ceiling. It never asks for
permission. Interactive threads use `request_sandbox_access` for a blocked path
that can be opened inside the sandbox. A `once` grant applies to one matching
filesystem tool operation in the requesting thread. Humans can choose `session`
for continuing path access, including later sandboxed shell commands. A child
resource grant stays within its active parent's filesystem permissions.

## Configuration

`SandboxConfig` is owned by `XBotv2.sandbox.api.models` and passed directly to
the plugin's `apply()` method:

| Field | Default | Meaning |
|---|---|---|
| enabled | true | use bubblewrap for Shell/filesystem execution |
| network | true | share host networking; false isolates the network namespace |
| external_read | readonly | external path read access |
| external_write | deny | external path write access |
| workspace_read | allow | workspace read access |
| workspace_write | allow | workspace write access |
| resources | [] | explicit path/access rules |

Access values: `allow`, `deny`, `readonly`, `readwrite`. There is no
sandbox `ask` state. Resources have `path: str` and `access`; paths can
use `$${workspace}`, `$${data_dir}`, and other existing RuntimeVariables.
An explicit `deny` masks the path and its descendants. It takes precedence over
other rules and existing grants. Among remaining resource rules the most
specific path wins, with the first rule winning ties.

Human commands:
- `/sandbox status`
- `/sandbox resources`
- `/sandbox set network false`
- `/sandbox set external_write deny`
- `/sandbox add readonly /path/to/reference`
- `/sandbox remove 1`
- `/sandbox reset [key]`

These call the settings service, persist the explicit session policy, and emit
`PLUGIN_CONFIG_CHANGED` after the write. Adding a resource copies the effective
resource list into the session override so active rules continue to apply.
Resource indexes refer only to the current session overlay.
They affect later Tool invocations; an already running process keeps its
original mounts.

## Capability API

`SandboxPort` exposes `run_shell`, `filesystem`, path resolution and access checks. `SandboxPolicy` additionally provides these implementation methods:

- `run_shell_to_file(command, output, *, shell=None, cwd=None)` captures original combined bytes from launch and returns the exit code for shell tools.
- `run_shell(command, *, shell=None, cwd=None)` returns text for skill prompt preprocessing.
- `filesystem(operation, args)`
- `resolve_read_path(path)`, `resolve_write_path(path)`
- `check_filesystem_access(operation, args)`
- `check_tool_access(tool_name, args)`
- `describe()`, `export_config()`

A Tool registers through the standard tool service so guards run before execution. It
then uses the sandbox capability for I/O. Calling the handler directly or raw
`os`/`subprocess` does not gain isolation merely because a Tool was registered.

`shell` and `start_shell` accept `sandbox_permissions="require_escalated"`
and a justification for host execution. The permission guard owns that approval
for both main and child threads. Read, edit, and path tools use the configured
executor. A missing or failed bubblewrap backend fails closed when isolation
is active. A disabled sandbox contributes no restrictions. An active ancestor
still constrains ordinary child calls.

## Paths and OS behavior

All relative paths, including `session/...`, are workspace-relative.
Artifacts use absolute paths resolved by ArtifactStore. Runtime directory
values come from the existing `RuntimeVariables.for_thread(...)` instance;
do not add another path service or a context hook.

The host root is normally read-only. With external reads denied it is hidden
and explicit read-only mounts supply system executables/libraries, Python's
base installation, and selected resolver/TLS files. Workspace/data/resources
retain their explicit mounts. This intentionally exposes runtime dependencies.

Sandboxed tools share a private `/tmp` and `TMPDIR` for the runtime's lifetime.
The runtime removes it on shutdown. It is separate from the host's `/tmp` and
the next runtime gets a fresh directory. Runtime data and workspace `.xbot`
remain read-only. A writable workspace gets its configuration directory before
the read-only mount is installed. Denied resources are masked.

Bubblewrap isolates Tool subprocesses, not the server or trusted Python plugin
process. Shared networking can reach host services. Read-only sockets are not
a service authorization boundary. Do not claim hostile-plugin isolation.

## Testing and related contracts

Use real bubblewrap to verify mount behavior, denied writes, and explicit escape;
a mocked policy tests only decisions. In a restricted outer sandbox, report
namespace restrictions and use the approved test environment.

See [permissions configuration](../../permissions/doc/configuration.md) for authorization and approval, and [session reference](../../session/doc/design.md) for path and identity ownership.
