# Sandbox

The thread-scoped sandbox registers a monotonic tool guard, provides `SANDBOX`,
and executes shell and filesystem operations through bubblewrap. It depends on
thread paths, settings, runtime variables, commands, the tool registry and the
permissions approval service. Its policy tracks the effective configuration;
processes and mounts exist for the duration of execution. Physical filesystem operations and the worker entry point are provided by
`core.api.filesystem`; tool-to-operation mapping belongs to `coretools.api.filesystem`.

`SandboxConfig` controls enabled, network, workspace and external read/write
access, and resource rules. `/sandbox` inspects and updates session policy.
Interactive threads register `request_sandbox_access` through the standard
tool registry and submit named requests through `ApprovalPort.request`. One-use
grants apply to the next sandboxed execution. Session grants from the main
thread update session settings. A grant from a child thread lasts until that
thread closes or is unloaded, and stays within the parent's effective access.
Sandbox enforcement itself does not ask for approval. Tool permission grants
leave sandbox policy unchanged.

Path access, Bubblewrap mounts and network access compose with the live
parent policy. A child role can tighten those settings. Existing processes
keep the sandbox mounted at launch.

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
