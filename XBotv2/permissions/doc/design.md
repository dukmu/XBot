# Permissions

## Plugin contract

### Loading and configuration

Tree `permissions` binds its process grant domain and a required child policy facet. The bundled policy defaults to `ask`. `PermissionPolicy` owns strict rules and role overrides.

### Public surfaces and ownership

`PERMISSIONS` checks tool authorization. `PATH_PERMISSIONS` owns path decisions and supplies the Sandbox executor. `APPROVAL` requests a typed decision. The registered guard consumes one-use grants. `/permission` and the permission resource expose policy controls.

### Events and failure behavior

`THREAD_INITIALIZED`, `AGENT_CONFIGURED` and `PLUGIN_CONFIG_CHANGED` apply the thread policy. The main thread's reviewer reads its `LOOP_STATE`, `MODEL`, and `LLM` services. Child threads share that reviewer through their existing parent link. The reviewer emits typed `permission_review` status frames. A child frame also reaches the main thread's client stream with its original thread ID. Explicit takeover cancels only the auxiliary judge and opens the same request through the interaction router in its originating thread. The permissions plugin announces the handoff after the manual waiter is registered. Closing a thread cancels its live tool calls and approvals.

### Model context and cache

Approvals and policy status are client facts. Review forks the active main request on the same model route, preserving its messages and tool definitions. The auxiliary call appends the policy and the proposed action. It only accepts a verdict and never executes tools. Without a live prefix or on another route it sends recent user instructions and the proposed action with no tools. Its usage is emitted as `AUXILIARY_USAGE_OBSERVED`. Only the ordinary tool outcome enters model history, so the stable prompt prefix and normal tool schemas need no review-specific injection.

### State and lifecycle

The plugin owns persisted human grants scoped by thread. The session overlay stores review settings. One-use decisions and pending waiters are live-only. The shared reviewer admits one active model call per session and denies further automatic reviews while busy. Changes to review settings invalidate in-flight verdicts. Parent policy can forbid or require approval for a child operation. Approved grants stay with the requesting thread. Permissions owns path grants and registers `request_access`. The executor uses the same effective rules when it builds mounts.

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
and grants. Tool approval cannot widen the path resources owned by Sandbox.
Use `request_access` to request a resource through that same approval service.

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

Permissions resolves logical artifacts through the shared ArtifactStore. Sandbox supplies isolated execution when enabled.

See the [complete configuration and examples](configuration.md#complete-configuration-example).
