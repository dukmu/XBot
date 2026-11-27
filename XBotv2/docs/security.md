# Security model

This page records the boundary rules. The executable schemas, guard order,
approval payloads, regex examples, and test patterns are in the skill's
[permissions](../.agents/skills/xbot-plugin-development/references/plugins/permissions.md)
and [sandbox](../.agents/skills/xbot-plugin-development/references/plugins/sandbox.md)
references.

## Two independent controls

The sandbox is a hard capability ceiling: mounts, network, workspace access,
runtime data visibility, and host execution are decided by sandbox policy.
The permission system is a Tool-call policy: it matches Tool names, parameter
values, and supported resolved filesystem paths using bounded full-match
regular expressions.

Tool permission and Sandbox access are separate decisions. An effective
Sandbox rejection blocks the operation. Child Tool policies, filesystem
mounts and network access compose with the live parent chain.

## Permission requests and approvals

`request_permission` asks for a future rule and never executes its target Tool.
It carries a Tool name, parameter patterns, and a reason. A running Tool's
`ask` decision carries the actual Tool call; these are deliberately different
payloads and share only the approval transport.

- `once`: one matching permission authorization attempt.
- `session`: persisted by Permissions for the current Agent thread;
  it survives restart/resume of that thread and is inherited by child Agents
  through the parent permission chain.
- `deny`: blocks a matching operation through the effective parent chain.

`check()` is a read-only policy query. The registered permission guard owns the
authorization attempt and consumes a matching one-shot grant only after the
final decision is `allow`. It must not log raw command bodies, patch content,
or permission regexes. Audit logs record request id, source, outcome, and
failure class.

While a turn is live, a client that reloads or reconnects rebuilds an
unanswered dialog from `OpenSessionResponse.pending_interactions`; clients must
not rely on the bounded event-replay window for a request that requires an
answer. TUI discovers pending requests across live threads in the session and
routes replies to the requesting thread. The owner's lifecycle controls when
a pending interaction closes.

## Sandbox and cwd

The shell workspace is the default cwd. Omitted cwd and the explicit workspace
cwd are normalized consistently. Host execution requires
`sandbox_permissions=require_escalated` and a nonempty justification. The
human `/sandbox` command updates policy. The `request_sandbox_access` Tool
submits a request for one resource through the approval service. A child
grant remains within the parent's policy. An approved one-use Sandbox grant
applies to the next sandboxed execution. A longer child grant lasts until
the thread closes or unloads, while a main-thread session grant updates the
session configuration.

The escalation parameter belongs to the shell Tool, not to permission policy.
The shell declares a typed per-call sandbox-escape predicate on its Tool
registration. The generic execution, permission, and sandbox layers consume
that declaration without hard-coding the shell name or its argument values. A
blanket Tool allow therefore still asks for approval unless an explicit allow
rule constrains the declared escape argument.

## Paths

`RuntimeVariables.for_thread(...)` and `ArtifactStore.model_path()` provide
absolute model-facing paths. Artifact IDs remain logical and persisted. A
relative Tool path resolves inside the workspace; `session/...` is an ordinary
workspace path, not a virtual storage prefix.
Permission `path_scope` is a bounded full-match regex over every resolved path
argument supported by the Tool operation. Config variables use `$${NAME}` and
are expanded by the shared configuration loader before plugin validation;
`${...}` remains literal. Variable values are inserted verbatim, including
regex metacharacters. See the [permission configuration guide](../.agents/skills/xbot-plugin-development/references/plugins/permissions.md#yaml-configuration-and-variable-expansion)
for rule fields, matching, examples, and precedence.

## Limits

Bubblewrap protects Tool subprocesses, not trusted Python plugins or the XBot
server itself. A malicious installed plugin can use host I/O. This is a
capability boundary for Agent Tools, not an untrusted-code sandbox.
