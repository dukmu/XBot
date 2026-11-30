# Security model

This page records the boundary rules. The executable schemas, guard order,
approval payloads, regex examples, and test patterns are in the skill's
[permissions](../permissions/doc/design.md)
and [sandbox](../sandbox/doc/design.md)
references.

## Permissions and execution isolation

Permissions owns tool rules, filesystem rules and approvals. Tool rules use
bounded full-match regular expressions. Filesystem rules check the resolved path
against the workspace, explicit resource rules and the parent thread's access.
Sandbox builds subprocess mounts from those rules and enforces isolation and
network settings.

## Approvals

There are two approval kinds. A permission request covers an ordinary `ask`
or a path grant via `request_access`. A sandbox escape covers a shell command that needs
host execution. An ancestor `ask` can be satisfied by approving the requesting
child's operation. Any applicable ancestor `deny` blocks it.

- `once`: one matching permission authorization attempt.
- `session`: an option for human reviewers. Tool grants, including scoped shell
  escapes, persist for the requesting thread. Other threads use their own grants.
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

With a sandbox active, `shell` and `start_shell` request host execution with
`sandbox_permissions=require_escalated` and a justification. A human session
grant matches the same tool, command, resolved cwd, and escape mode. A blanket
tool allow still prompts for host execution. When every sandbox layer is off,
ordinary calls use the host executor under tool permission rules.

`request_access` asks for a path grant within the parent thread’s access.
An explicit deny still applies. A one-use grant covers a single matching file
operation. `/permission` edits path policy and `/sandbox` edits isolation.

## Paths

`RuntimeVariables.for_thread(...)` and `ArtifactStore.model_path()` provide
absolute model-facing paths. Artifact IDs remain logical and persisted. A
relative Tool path resolves inside the workspace; `session/...` is an ordinary
workspace path, not a virtual storage prefix.
Configure filesystem resource roots in `permissions.paths.resources`. The same resource policy serves
preflight checks, approvals and the execution sandbox. Tool rules govern action approval.

## Limits

Bubblewrap protects Tool subprocesses, not trusted Python plugins or the XBot
server itself. A malicious installed plugin can use host I/O. This is a
capability boundary for Agent Tools, not an untrusted-code sandbox.
