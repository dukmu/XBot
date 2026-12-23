# Sandbox

## Plugin contract

### Loading and configuration

Tree `sandbox` mounts one process-owned scratch directory and a thread-scoped
`SandboxExecutor`. The executor reads the required `PATH_PERMISSIONS` port and
the live parent executor. Both paths apply the same workspace and resource policy.

### Public surfaces and ownership

`SANDBOX` exposes shell and filesystem execution. Sandbox translates path rules
into OS bindings and masks. Permissions owns path rules, path authorization and
`request_access`. The filesystem worker consumes one-use path grants for the
specific operation whose arguments it receives.

### Events and failure behavior

The executor answers CoreTools' filesystem, shell and egress hooks. It refreshes
isolation options on `PLUGIN_CONFIG_CHANGED` and Agent selection. Missing
required isolation fails closed.

### Model context and cache

On `CONTEXT_COMPONENTS_BUILT` Sandbox adds the workspace, isolation mode and
default access summary to the system prefix. Resource approvals live in the
Permissions service and enter the conversation as ordinary tool results.

### State and lifecycle

The private scratch directory survives until runtime shutdown. Existing shell
processes retain their launch mounts. New operations see updated Permissions
rules. With a hidden host root, both execution paths retain system programs,
shared libraries and DNS/TLS files. The filesystem worker also gets its
implementation and the Python installation prefix. A separate user-installed
Python tree is hidden from shell commands unless the path policy grants it.
Android needs the runtime prefix for its system shell. For a project that
requires a particular virtual environment, grant only its directory read
access through Permissions.

### Verification

Use `sandbox/tests/test_sandbox.py` with bubblewrap or abwrap for shell mounts,
parent ceilings and temporary directory lifetime. Approval and replay of stored
grants belong to the Permissions tests.

See the [complete configuration and examples](configuration.md#complete-configuration-example).
