# Using XBot Python

## Start and configure a session

```sh
xbot tui --workspace .
xbot once --provider mock "Check that XBot starts"
xbot session list --data-dir ./xbot-data
xbot tui --data-dir ./xbot-data --session "$SESSION_ID"
```

`serve` runs the HTTP/SSE service, `web` opens the Web workbench when its
bundle is installed, and `acp` serves an ACP editor integration. TUI can attach
to a running service with `--server`. `once` is noninteractive. Tools that ask
the human are unavailable in that mode. A configured automatic reviewer can
resolve eligible tool approvals. Requests that still need a person fail closed.

The data root defaults to `~/.xbot`; `--data-dir` or `XBOT_DATA_DIR` selects
another one. Agents reads the workspace's `AGENTS.md` at context build.
Set `agents.config.workspace_instructions: false` in a plugin overlay to
disable it. Agent roles use
`.agents/<name>.md` under the data root or workspace, with the workspace taking
precedence. Plugin configuration merges the bundled tree, global
`<data-dir>/config/plugins.yaml`, workspace `<workspace>/.xbot/plugins.yaml`,
session overlay, and explicit runtime overrides, in that order. Open
`/settings` or click it below the composer. Choose a scope and use Override
to edit an inherited field. Reset restores inheritance. Runtime variables
shows the current thread's read-only `$${name}` values. Plugin overlay opens
the YAML source. Ctrl+F finds text, Ctrl+G reviews changes, and Ctrl+S saves.
Close keeps a draft for the next `/settings`. Run `/reload` to apply changes.
Set `textual-tui.config.expanded_block_lines` to control the scrollable height
of expanded tool blocks. The bundled setting is 12 rows.

The bundled default uses OpenCode Go and `deepseek-v4.1-flash` at `high`
effort. Store the credential in `OPENCODEGO_API_KEY`. Use `/setup <provider>
[API_KEY_ENV]` to prepare a different global selection, or use `/provider`,
`/model`, and `/effort` for the active thread. `/attach <path>` attaches an
image to the next message when the selected model supports image input.

## Work in the terminal

| Need | Use |
|---|---|
| Inspect available human commands or an individual command | `/help` or `/help <command>` |
| Select or edit an Agent role | `/agent list`, `/agent use <name>`, or `/agent-new <name>` |
| View a child or older thread | `/thread <id>` |
| Recover interrupted input or inspect a stopped execution | `/recover`, `/recover-children`, or `/recover-tools` |
| Inspect background jobs and saved output | `/jobs` and `/jobs history`. The Agent uses `job` to list, wait, cancel or read output. |
| Keep a durable objective or compact the model's working set | `/goal` or `/compact` when the corresponding owner is loaded |
| Inspect permissions and filesystem policy | `/permission` and `/sandbox` |

TUI status slots describe the active run, model/context, and loaded plugin
state. System notices and attributed context are separate from user input.
Use the saved transcript and recovery views for prior actions. A dispatched
tool with no saved result has an unknown outcome. Check its effects before
repeating it. [Client behavior and event types](client-runtime.md)

## Delegate and approve work

A role declares `mode: primary`, `subagent`, or `all` in its Markdown
frontmatter. It can set `tool_policy`, `model_policy`, and execution `limits`.
Active plugins validate any `plugin_config` entries they own. Permissions and
Sandbox consume their own role settings.

Use `permissions.agent_policies` in the Permissions plugin YAML for role defaults.
The role's Markdown `plugin_config.permissions` overlays the fields it declares.
For example, the following role disables network access and narrows file reads
while inheriting the existing tool rules.

```yaml
plugin_config:
  sandbox:
    network: false
  permissions:
    paths:
      external_read: deny
```

File access remains under Permissions. The role's Sandbox settings apply to
process isolation and network access. Parent restrictions still apply.

Use the `subagent` Tool to discover eligible roles, start a child, or list
direct children. Use `interact` to send a follow-up, wait, interrupt, close,
or resume. Keep a child's thread ID across follow-ups. Prefer a background
child when the parent can continue independently. Closing a child releases
its live runtime and preserves its history. Resume wakes the selected child
on demand. A child starts with its parent's current provider unless its role
specifies a route. A resumed child uses its saved selection.

The Tool registry intersects the child's tools with its ancestors' effective
tools. An ancestor `ask` can be resolved by approving the child's particular
operation. An ancestor `deny` still blocks it. The TUI shows the requesting
thread and keeps the grant scoped to that thread. [Subagents](../../../../subagents/doc/design.md)

| Need | Tool or argument |
| --- | --- |
| Normal tool approval | Call the tool directly. Its `ask` opens approval. |
| Read or write a blocked file or directory inside the sandbox | `request_access`. Ask for the smallest authorized directory once when working on multiple descendants. A one-use grant matches one operation, and the parent sandbox stays in force. |
| Run one shell command on the host with an active sandbox | `shell` or `start_shell` with `sandbox_permissions=require_escalated` and a reason. |

An automatic approval is one-use. A human session grant for host execution
matches the approved tool, command, and working directory. Set `review.mode`
to `auto_review` under `config` in the Permissions plugin entry. With
`model_route: null`, the reviewer uses
the main thread's current provider and model, including for child requests.
Esc during review opens ordinary manual approval. Read a denial's reason
before choosing another action. [Approval rules](../../../../permissions/doc/configuration.md#typed-approval-interaction)

## Choose the Agent capability

Use the normal Tool registry and progressively discover groups related to
the task. CoreTools supplies filesystem and Shell operations. The Browser
plugin supplies `web_search` and `web_fetch`; interactive browser tools also
require Playwright and Chromium. Skills loads focused instructions when the
Agent activates a discovered Skill. Model-initiated Skill loads follow the
normal Tool permission policy. The human can invoke an available Skill as
a slash prompt. MCP adds tools, resources, and prompts
through its own integration. Jobs manages background Shell jobs. Subagents
has its own thread lifecycle. Goal tracks an objective, Todo tracks a
checklist, and Team manages coordination boards when enabled.
[Built-in capabilities](../../../../docs/plugins.md#bundled-plugin-contracts)

When the model needs less history, use Compact. The working set keeps an
attributed summary and recent complete turns. The transcript remains
available through paginated reads, and large bodies or media can be fetched
through their artifact references. [History and storage](session-trace.md)
