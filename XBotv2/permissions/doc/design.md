# Permissions

## Plugin contract

### Loading and configuration

Tree `permissions` binds its process grant domain and a required child policy facet. The bundled policy defaults to `ask`. `PermissionPolicy` owns strict rules and role overrides.

### Public surfaces and ownership

`PERMISSIONS` checks authorization; `APPROVAL` requests a typed decision. The registered guard consumes one-use grants. `/permission` and the permission resource expose policy controls.

### Events and failure behavior

`THREAD_INITIALIZED`, `AGENT_CONFIGURED` and `PLUGIN_CONFIG_CHANGED` apply the thread policy. Request and result events go through the common client interaction transport. A session close cancels waiters.

### Model context and cache

Approvals and policy status are client facts. A Tool execution or denial can add an ordinary Tool outcome to model history. The policy does not rewrite the system message or historical Tool arguments.

### State and lifecycle

The plugin owns persisted grants scoped by thread. One-use decisions and pending waiters are live-only. A child policy intersects with the parent. Permission approval does not change sandbox mounts.

### Verification

Use `permissions/tests/test_security_boundaries.py` and `test_configuration_layers.py` for inherited denials, matching, and policy edits. Exercise approval through a client event rather than a direct handler call.

The thread-scoped component evaluates layered policies, registers a final guard
with the standard tool service, and owns approval interactions. It depends on
settings, the tool registry, interaction transport, state, and Agent selection.
It holds transient one-shot grants and persists session grants in the thread's
`permissions` storage domain; closing a session cancels pending approvals.

`PermissionPolicy` configures regular-expression rules and a default decision.
The merged plugin configuration is evaluated once; Agent and parent thread
policies remain separate restrictive boundaries. An explicit deny wins. The guard consumes a
one-shot grant only on allow. `/permission` inspects and updates session policy
and grants. `request_permission` is available in interactive sessions and asks
for authorization of future calls. Approvals never widen sandbox policy.

Consumers use `PERMISSIONS` for `check()` or `APPROVAL` for a typed
`PermissionRequest` and await `request()`. The plugin publishes typed permission
request and decision events. Clients respond through the existing interaction
route. See [configuration and usage](configuration.md) for policy layers, matching, commands and approval interactions.

```python
from XBotv2.permissions.api.models import PERMISSIONS

decision = ctx.require(PERMISSIONS).check("shell", {"command": "git status"})
```

This query does not consume a grant; the registered tool guard owns authorization.

Permissions marks its storage owner handled during fork. The new session starts without the source's approved grants.

When evaluating a filesystem `path_scope`, the mounted policy resolves managed
artifact IDs and cache paths through the common ArtifactStore path contract.
The original argument patterns and approval payload are unchanged. Sandbox and
actual read execution use that same physical target; runtime materialization
pins grant lifetime only, not permission or sandbox escape.
