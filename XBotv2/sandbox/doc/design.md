# Sandbox

## Plugin contract

### Loading and configuration

Tree `sandbox` mounts process scratch storage and a thread policy. The facet requires subagent mounting when present on the parent. Session updates use `SandboxConfig`; `/sandbox` can affect later executions.

### Public surfaces and ownership

`SANDBOX` in `api/models.py` supplies filesystem and shell capabilities. `request_sandbox_access` uses the common approval service within the live parent ceiling. Command registration is attached when `COMMANDS` is available.

### Events and failure behavior

The thread listens for `PLUGIN_CONFIG_CHANGED` and Agent changes. It answers CoreTools' filesystem, shell and egress hooks. Missing required isolation fails closed.

### Model context and cache

On `CONTEXT_COMPONENTS_BUILT` Sandbox contributes its policy description to `system_prefix`. The text is stable during a fixed policy. Changing the effective policy legitimately changes the early system prefix.

### State and lifecycle

The process owns one private sandbox scratch directory per runtime. The thread owns policy and ephemeral grants. Running processes retain launch mounts. The private scratch is removed at runtime close.

### Verification

Use `sandbox/tests/test_sandbox.py` and `test_sandbox_access_tool.py`. Actual mount behavior and the shared temporary directory need a real bubblewrap or abwrap runtime.

The thread-scoped sandbox registers a monotonic tool guard, provides `SANDBOX`,
and executes shell and filesystem operations through bubblewrap. It depends on
thread paths, settings, runtime variables and the tool registry. Commands
and interactive approval integrations mount with their respective services. Its policy tracks the effective configuration;
processes and mounts exist for the duration of execution. Physical filesystem operations and the worker entry point are provided by
`core.api.filesystem`; tool-to-operation mapping belongs to `coretools.api.filesystem`.

`SandboxConfig` controls enabled, network, workspace and external read/write
access, and resource rules. `/sandbox` inspects and updates session policy.
Interactive threads register `request_sandbox_access` through the standard
tool registry and submit named requests through `ApprovalPort.request`. A
one-use resource grant adds mounts for a matching filesystem operation only.
Human session grants from the main thread update session settings. A child
session grant stays live until that thread closes or is unloaded and remains
within the parent's effective access. Explicit denies mask paths even when an
existing grant includes them.

Path access, Bubblewrap mounts and network access compose with the live
parent policy. Disabled layers contribute no restrictions. Existing processes
keep the sandbox mounted at launch. A shell escape goes through its own tool
permission request and uses the host executor when approved.

Tool handlers resolve `SANDBOX` and call `run_shell`, `filesystem` or path
queries after the normal tool guards have run. Policy changes affect later
executions. See [configuration and usage](configuration.md) for defaults, commands and execution behavior.

```python
from XBotv2.sandbox.api.models import SANDBOX

resolved = ctx.require(SANDBOX).resolve_read_path("src/main.py")
```

The mounted policy shares ArtifactStore's managed-path resolver with permission
path scopes and coretools. Current-session artifact/cache roots are read-only
managed roots. Resolving a logical ref does not rewrite the ToolCall or bypass
guards, approval, mount policy, or process isolation.
