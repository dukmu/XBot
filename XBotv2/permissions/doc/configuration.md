# `permissions`

Owns tool authorization, filesystem path policy and live approvals.
Sandbox enforces these path rules for its subprocesses. Register Tools through the
standard tool service so the permission guard evaluates them.

- **Import/profile:** `XBotv2.permissions.impl.plugin`, Agent profile.
- **Source:** `permissions/api/` for contracts and `permissions/impl/` for behavior.
- **Provides:** `permissions` (`PermissionsPort`) `approval` (`ApprovalPort`), and `permissions.paths` (`PathPermissionsPort`).
- **Resource requests:** Interactive Agents use `request_access`.
  Ordinary Tool and host-shell approvals open when the Agent calls the Tool.
- **Commands:** `/permission` inspects and updates session policy/grants.
- **Routes:** Permissions owns `permission-response` and
  `permission-review/takeover` under
  `/sessions/{session_id}/threads/{thread_id}/interactions`. Both use `POST`.

## Policy contracts

```python
class PermissionRule(BaseModel):
    tool_pattern: str
    param_patterns: dict[str, str] = {}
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
mappings. Later scalar and list values replace earlier values. Permissions
applies `agent_policies` by agent name, then merges the fields defined in that
role's `plugin_config.permissions` frontmatter. A role that only overrides
`paths` inherits its configured tool rules and default decision. The loader
expands variables before Permissions parses both layers.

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

Tool names and named parameter values use bounded, full-match regular
expressions. Omitted parameters are unrestricted. Structured values are
serialized as canonical JSON before matching.

### Filesystem paths

Example plugin configuration:

```yaml
plugins:
  - id: permissions
    config:
      paths:
        workspace_read: allow
        workspace_write: allow
        external_read: readonly
        external_write: deny
        resources:
          - path: "$${workspace}/private"
            access: deny
```

Use `allow`, `readwrite`, `readonly` or `deny`. A relative path in the
configuration is relative to the runtime data directory. Agent tool and human
command paths resolve relative to the active workspace. Explicit denies cover
descendants and take precedence over approved grants. Other rules use the most
specific path, with the first rule winning ties. Child rules intersect with the
parent's live access. Agents can use `plugin_config.permissions.paths` to
override defaults and add rules.

`/permission paths` lists configured rules and indexed thread rules.
`/permission add readonly /path/to/reference` and `/permission remove 1`
edit the current thread's saved path rules. Use
`/permission path external_write deny` for a session default and
`/permission path external_write reset` to restore its configured value.

A one-use path approval applies to one matching filesystem operation.
Session path approvals persist for the requesting thread and can supply mounts
to later sandboxed shells. Current-session managed data stays read-only.
The path policy enforces file tools with isolation enabled or disabled.

## Typed approval interaction

`PermissionRequest.approval_kind` distinguishes two requests.

| Kind | When to use |
| --- | --- |
| `permission` | Call a Tool for its normal `ask` prompt. Use `request_access` for read or write access to a file or directory under the thread’s path rules. |
| `sandbox_escape` | Use `shell` or `start_shell` with `sandbox_permissions=require_escalated` and a justification when that command needs host execution. A child can submit the same request when its ancestor policies permit review. |

The human can choose `once` or `session` for either kind. A saved escape grant
applies to the same tool, command, resolved working directory, and escape mode
in the requesting thread. Older ordinary grants do not count as host approval.
With no active sandbox, use ordinary tool calls and the same permission rules.

The interaction includes `interaction_id`, `source`, `reason`,
`resume_supported`, and a discriminated subject.

- `ToolPermission(kind="tool", tool_call=...)` describes a concrete Tool call
  paused at an `ask` decision.
- `NamedPermission(kind="named", tool=..., params=...)` describes the resource
  and requested access for `request_access`.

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

Only requests that pass the configured permission checks qualify.
The judge can approve the exact action or resource once, or deny it with a
reason. Broad requests, sensitive evidence, invalid responses,
provider failures, and timeouts are denied with an explanation. A
one-use resource grant applies to a matching filesystem tool in the requesting
thread. Concurrent requests wait for the active review. If the review settings
change while a request waits, it is denied. On the same model route, the judge
receives the live main request with the review instructions and action appended.
For a separate route or when no live request remains, the judge receives recent
user instructions and the action without the conversation or tool definitions. The TUI displays the requesting thread, outcome, and reason.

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
- Keep permission grants in the owning state namespace. Path grants feed the executor through the Permissions API.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`default_decision` is the fallback for tool calls. `rules` match tool names
and optional parameter regexes. `paths` controls the workspace, external
paths and explicit resources. `agent_policies` applies role-specific rules
and optional path overrides. See the fixed-route and inherited-route
approval examples in the next section.

```yaml
plugins:
- id: permissions
  config:
    default_decision: ask
    paths:
      external_read: readonly
      external_write: deny
      workspace_read: allow
      workspace_write: allow
      resources: []
    review:
      mode: human
      model_route: null
      timeout_seconds: 30
    agent_policies:
      Explorer:
        default_decision: allow
        rules:
        - tool_pattern: (?:edit|path|shell|start_shell|.*subagent.*)
          decision: deny
    rules:
    - tool_pattern: goal
      decision: allow
    - tool_pattern: compact
      decision: allow
    - tool_pattern: job
      decision: allow
    - tool_pattern: (?:subagent|interact)
      decision: allow
    - tool_pattern: (?:notify_user|ask_user|request_access)
      decision: allow
    - tool_pattern: (?:search|discover_tools|list_models)
      decision: allow
    - tool_pattern: (?:web_search|web_fetch|browser_open|browser_snapshot|browser_screenshot|browser_close)
      decision: allow
    - tool_pattern: todo
      param_patterns:
        action: (?:add|get|update|list|depends|stats)
      decision: allow
    - tool_pattern: read
      decision: allow
    - tool_pattern: recover_tools
      decision: allow
    - tool_pattern: edit
      decision: allow
    - tool_pattern: path
      param_patterns:
        operation: mkdir
      decision: allow
    - tool_pattern: path
      param_patterns:
        operation: copy
        overwrite: (?:false|False)
      decision: allow
    - tool_pattern: (?:shell|start_shell)
      decision: allow
    - tool_pattern: (?:browser_click|browser_fill|browser_press|browser_select)
      decision: allow
    - tool_pattern: path
      decision: ask
    - tool_pattern: .*
      param_patterns:
        command: rm -rf /.*
      decision: deny
```

### Route automatic approval to a configured model

Inherit the main thread's active model and reasoning effort:


```yaml
plugins:
- id: permissions
  config:
    review:
      mode: auto_review
      model_route: null
      timeout_seconds: 30
```

Pin an explicit model in the LLM catalog:


```yaml
plugins:
- id: permissions
  config:
    review:
      mode: auto_review
      model_route:
        provider: opencode-go
        model: deepseek-v4.1-flash
      timeout_seconds: 45
```

These overlays change the reviewer without modifying the tool rules or path
grants. The pinned provider must be configured and have credentials available
to the server. The timer covers the review request. Set `mode: human` to use
the interactive prompt for subsequent requests. The review setting can also
be changed for the current session with `/permission review auto_review`.
