# Sandbox configuration

The `sandbox` plugin runs shell and filesystem subprocesses through bubblewrap
or abwrap. Its plugin configuration has two fields.

| Field | Default | Effect |
|---|---|---|
| `enabled` | `true` | Start supported tool subprocesses with execution isolation. |
| `network` | `true` | Share host networking. Set it to `false` to isolate network access when Sandbox is active. |

Use `/sandbox status`, `/sandbox set enabled true`, `/sandbox set network false`,
or `/sandbox reset [enabled|network]` in an interactive session. A child thread
inherits the parent's active isolation and network restrictions. An already
running process keeps its original mounts.

Configure workspace and external filesystem access under `permissions.paths`.
Use `/permission paths` to see the live rules and `/permission add` to grant a
path as a human. Agents use `request_access` to request path access.
[Permissions configuration](../../permissions/doc/configuration.md)

With isolation enabled, `shell` and `start_shell` can request host execution
using `sandbox_permissions="require_escalated"` and a justification. Permissions
handles that approval. With isolation disabled, filesystem tools continue to
enforce Permissions path rules and shell calls use the ordinary tool policy.

A missing isolation backend fails closed. Sandboxed subprocesses share a
private `/tmp` for the lifetime of the runtime. Runtime data and workspace
configuration remain read-only, and explicitly denied paths are masked.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`enabled` controls OS isolation for new tool subprocesses. `network` controls
network sharing when that isolation is active. File path rules and grants
are configured in `permissions.paths`.

```yaml
plugins:
- id: sandbox
  config:
    enabled: true
    network: true
```
