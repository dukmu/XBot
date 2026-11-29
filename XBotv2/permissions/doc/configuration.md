# `permissions`

Owns Tool-call authorization, permission policy, and live permission approvals.
Sandbox policy is a separate execution ceiling. Register Tools through the
standard tool service so the permission guard evaluates them.

- **Import/profile:** `XBotv2.permissions.impl.plugin`, Agent profile.
- **Source:** `permissions/api/` for contracts and `permissions/impl/` for behavior.
- **Provides:** `permissions` (`PermissionsPort`) and `approval` (`ApprovalPort`).
- **Tool:** `request_permission` is registered only in interactive sessions;
  it requests a rule for future matching calls and never invokes the named Tool.
- **Commands:** `/permission` inspects and updates session policy/grants.
- **Routes:** Permissions owns
  `POST /sessions/{session_id}/threads/{thread_id}/interactions/permission-response`.

## Policy contracts

```python
class PermissionRule(BaseModel):
    tool_pattern: str
    param_patterns: dict[str, str] = {}
    path_scope: str | None = None
    decision: Literal["allow", "deny", "ask"]

class PermissionPolicy(BaseModel):
    rules: tuple[PermissionRule, ...] = ()
    default_decision: Literal["allow", "deny", "ask"] = "ask"
```

### YAML configuration and variable expansion

Permission policies are part of the normal plugin configuration tree. The
shared configuration loader expands variables before plugin schema validation
and before constructing `PermissionPolicy`; the permissions plugin receives
plain, already-expanded strings and never expands variables itself.

Put the `permissions` entry in the normal plugin tree. The configuration
layers are loaded in this order: built-in tree, global
`<data-dir>/config/plugins.yaml`, workspace `<workspace>/.xbot/plugins.yaml`,
then the active session's `<data-dir>/sessions/<session-id>/config.yaml`.
Later layers patch earlier entries by plugin id and recursively merge config
mappings; later scalar/list values replace earlier values. Agent frontmatter can declare its policy under `plugin_config.permissions`. The Permissions entry can also declare `agent_policies` by Agent name. The owner parses both after the loader expands variables.

The resulting permission configuration is evaluated once. In particular, a
later `rules` list replaces the earlier list completely, including any deny
rules it contained; retain those rules explicitly if they should still apply.
Changing one session rule through `/permission set` creates a session `rules`
list and therefore replaces the lower-priority list under the same merge rule.
Removing the last session rule restores the lower-priority list. Approved grants are stored with the thread that received them and expire for purposes of a fork.

Use `$${NAME}` for a runtime variable and `$${env:NAME}` for an environment
variable. Environment references resolve while configuration files are read;
runtime references resolve when the session configuration is assembled.
Expansion substitutes the variable value verbatim. It does not quote or escape
the value for a regex. A single-dollar `${...}` is ordinary text and remains
unchanged, so regex syntax containing braces is not mistaken for interpolation.
For example, `'$${workspace}/src/.*\.py'` expands the workspace prefix and
leaves the regex suffix for the permission matcher. The explicit Markdown
``var`` block used in Agent prompts is a separate prompt-substitution syntax.

### Rule matching

`tool_pattern`, every value in `param_patterns`, and `path_scope` are bounded,
full-match regular expressions. A rule matches only when its tool pattern
matches, every named parameter exists and matches, and its path scope matches.
Parameters omitted from `param_patterns` are unrestricted. Structured
parameter values are serialized as canonical JSON before matching.

`path_scope` is applied only to filesystem path arguments supported by the
Tool operation. Each such argument is resolved to an absolute path (relative
paths are based at the runtime workspace and symlinks are resolved), then the
regex must full-match that resolved path. If an operation has multiple path
arguments, all of them must match. It is a path regex, not a directory-root
field: use `'$${workspace}/.*'` to scope all paths under the workspace, or add
regex constraints for narrower scopes.

Example plugin configuration:

```yaml
- id: permissions
  name: permissions
  config:
    default_decision: ask
    rules:
      - tool_pattern: edit
        param_patterns:
          mode: '(?:write|replace|patch)'
        path_scope: '$${workspace}/(?:src|tests)/.*\.py'
        decision: allow
      - tool_pattern: shell
        param_patterns:
          command: 'git status(?: --short)?'
        decision: allow
      - tool_pattern: '.*'
        param_patterns:
          command: 'rm -rf /.*'
        decision: deny
```

An environment value is written in the same YAML string form, for example
`path_scope: '$${env:PROJECT_ROOT}/src/.*'`; it must be set when configuration
is read. Runtime references such as `$${workspace}` are resolved when the
active session/thread's plugin tree is assembled. Expansion applies to string
values in nested plugin configuration, not mapping keys. A reference to an
unknown runtime variable or an unset environment variable fails loading with
an error rather than being kept or silently treated as empty.

The configuration layer expands `$${workspace}` before validation; the
permission rule then matches the resolved absolute path. Regex metacharacters
in the inserted value retain their regex meaning by design. Patterns are
compiled when installed and matching has pattern-size, input-size, time, and
aggregate-call limits. Invalid patterns or exhausted budgets raise a clear
error; they are never treated as a non-match that grants access.

### Decision precedence

Within one policy, a matching explicit deny wins. Otherwise a matching allow
wins over a matching ask; if neither matches, `default_decision` applies.
Any deny in the thread's policy or an ancestor's policy blocks the call.
When a policy in that chain says `ask`, one approval can satisfy it for the
requesting thread. Grants stay with that thread and are never inherited.
A one-use grant is consumed when its matching call is admitted. A session
grant is persisted in the thread's `permissions` domain and restored on resume.

`PermissionsPort.check()` is a read-only policy query. The registered
permission guard owns authorization and consumes a one-shot grant only after
its final decision is `allow`; Tool handlers must not repeat permission checks.
Sandbox and other enforcement guards run before the approval guard. An active
sandbox continues to enforce its paths on ordinary calls. A tool declares host
execution through its `sandbox_escape` predicate. A general tool allow still
requires review for this action unless the configured allow constrains the
escape parameter or the thread has a matching host-execution grant.

## Typed approval interaction

`PermissionRequest.approval_kind` distinguishes two requests.

| Kind | When to use |
| --- | --- |
| `permission` | Call a tool to trigger its normal `ask`. Use `request_permission` to ask in advance for a matching tool call. Use `request_sandbox_access` to ask for read or write on a specific path while keeping an active sandbox. |
| `sandbox_escape` | Use `shell` or `start_shell` with `sandbox_permissions=require_escalated` and a justification when that command needs host execution. A child can submit the same request when its ancestor policies permit review. |

The human can choose `once` or `session` for either kind. A saved escape grant
applies to the same tool, command, resolved working directory, and escape mode
in the requesting thread. Older ordinary grants do not count as host approval.
With no active sandbox, use ordinary tool calls and the same permission rules.

The interaction includes `interaction_id`, `source`, `reason`,
`resume_supported`, and a discriminated subject.

- `ToolPermission(kind="tool", tool_call=...)` describes a concrete Tool call
  paused at an `ask` decision.
- `NamedPermission(kind="named", tool=..., params=...)` requests a rule for
  future calls, as used by `request_permission`.

The client response contract is:

```python
class PermissionResponseRequest:
    request_id: str
    decision: Literal["allow", "deny"]
    scope: Literal["once", "session"] = "once"
```

The route's `request_id` addresses the pending interaction. It is not a turn
ID. Approval decisions are `Allowed(scope="once"|"session")` or
`Denied(reason=...)`. Session snapshots expose pending interactions so a client
can rebuild unanswered dialogs on reconnect; event replay alone is not their
durable source. See [client-runtime.md](../../.agents/skills/xbot-plugin-development/references/client-runtime.md) for the client
contract.

## Human command

The `/permission` command accepts:

```text
/permission [status|list|rules|grants|set <tool> <decision>|reset <tool>|revoke <index>|clear-grants|review <human|auto_review>]
```

`status`, `rules`, and `list` report effective layers and the session override;
`grants` lists persisted session grants; `set` and `reset` modify the session
policy; `revoke` removes one indexed session grant; `clear-grants` removes all
session grants. This command is human-facing and is separate from the Agent
Tool and the permission-response route.

The policy API's `effective_permissions` is the merged configuration policy;
it does not include the selected Agent, parent thread, or transient grants.

## Automatic review

`/permission review auto_review` enables model review for the current session,
including child threads. Use `/permission review human` to return to human
review. The setting is saved with the session. `review.model_route` in the
`permissions` plugin config optionally pins a `provider` and `model` from the
LLM catalog. With `model_route: null`, each review uses the main thread's model
and effort at the start of the review, even after the main thread switches models.
The selected model's output budget includes reasoning. `review.timeout_seconds`
defaults to 30.

Only requests that pass the configured permission and sandbox checks qualify.
The judge can approve the exact action once or deny it with a reason. For
`request_permission`, automatic review requires literal constraints for the
whole tool schema. Broad requests, sensitive evidence, invalid responses, busy
reviewers, provider failures, and timeouts are denied with an explanation. A
one-use resource grant applies to a matching filesystem tool in the requesting
thread. The judge receives recent main-thread user instructions and the
bounded action. The TUI displays the requesting thread, outcome, and reason.

At the bottom of the TUI transcript, press `Esc` during an active review to
stop the judge and move that request to the standard manual approval prompt.
While reading older output, the first `Esc` returns to the bottom. Manual
approval offers allow once, allow for the session within scope, or deny. The
request ID, arguments, and origin stay the same across client reconnects. The
running turn waits for that decision. Future requests use the session's configured
review mode. The judge prompt stays outside the conversation. On denial, the
ordinary tool outcome carries the reason back to the requesting Agent.

## Plugin guidance

- Use the standard Tool registry; do not add another approval prompt or
  synthetic Tool execution path.
- Use `ApprovalPort` with a typed `PermissionRequest` for a live decision.
- Keep user-input elicitation separate: it answers a question and does not
  authorize a Tool.
- Keep permission grants in the owning state namespace. They are not plugin
  configuration and do not alter the sandbox.
