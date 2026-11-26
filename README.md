# XBotv2

**A readable, plugin-extensible client/server agent runtime.**

XBotv2 is a from-scratch AI agent runtime built around one rule: the agent
loop only does three things — **call the model, run the returned tools,
repeat**. Everything else lives in plugins that communicate through events
and injected services, never by reaching into the loop.

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Protocol](https://img.shields.io/badge/protocol-v3-1f6feb)
![Plugin runtime](https://img.shields.io/badge/plugins-XCore-7C3AED)
![Tests](https://img.shields.io/badge/tests-700%2B-brightgreen)

## Highlights

- **Minimal, readable core.** `agentloop/` owns the ReAct engine and the tool
  execution service; `core/` contains data contracts only. No framework DSL,
  no wrapper executors, no hidden state machines.
- **Plugin-first architecture.** A declarative `xcore.yaml` plugin tree plus
  global and workspace overlays. Plugins talk through events
  (`ctx.on(Events.X)`) and injected services (`ctx.tools`, `ctx.agents`,
  `ctx.permissions`, …); cross-plugin imports are enforced by an
  architecture check script.
- **Explicit permission and sandbox.** `allow` / `ask` / `deny` rules with
  parameter and resolved-path regexes are the approval channel; a
  Bubblewrap-based sandbox is a fail-closed enforcement backstop. The two
  never get merged.
- **Unified filesystem tools.** `read`, `edit`, `path`, and `search` cover
  UTF-8, binary, media, diffs, path operations, and search — one permission
  path per concrete operation.
- **One job lifecycle for background work.** Background shell commands and
  subagents share job lifecycle controls. The model's `job` tool can list,
  inspect, wait for, and cancel background work in the calling thread.
- **Workspace-native.** `AGENTS.md` is read for every model request,
  `<workspace>/.agents/*.md` define workspace Agents, and
  `<workspace>/.xbot/plugins.yaml` overlays the plugin tree — all owned by
  the `workspace_instructions` plugin.
- **Multiple clients, one protocol.** Textual TUI, Web workbench, terminal,
  and an Agent Client Protocol (ACP v1) adapter over the same HTTP/SSE
  (protocol v3) transport.
- **Provider-neutral adapters.** MiniMax, OpenAI, Anthropic, LM Studio, and
  Mock behind one normalized `Message` / `ModelResponse` contract.
- **Evaluation-driven.** A HarnessBench (104 tasks) + Inspect harness with
  per-commit result archives drives iteration instead of "tests are green".

## Quick start

```bash
# install the workspace (Python 3.11+, uv)
uv sync

# interactive TUI client
uv run xbot tui --workspace ./output

# try a local session without an API key
uv run xbot once --provider mock "Hello"

# HTTP/SSE API server
uv run xbot serve

# web workbench (build the frontend first: cd XBotv2/web && npm run build)
uv run xbot web

# Agent Client Protocol adapter
uv run xbot acp
```

`xbot once` is non-interactive: `ask_user` and `request_permission` are
hidden, and permission rules that require confirmation fail closed instead of
waiting forever. Use `--session <id>` to continue a saved session with a new
prompt. The exit status is 0 for a completed input, 1 for an execution failure,
2 for incorrect arguments or startup configuration, and 130 for cancellation.
The completed answer goes to stdout and execution notices go to stderr.
Run `uv run xbot --help` for every mode and option.

Run `xbot doctor --provider mock` to check local startup configuration, or omit
`--provider` to check the configured default. Use `--json` for scripts. The
check reports configuration layers, data directory access, shared store
manifest validity, the selected model and credential status, and installed
plugin declarations. It runs without loading plugins or making model requests.
It returns 2 for a startup configuration error and 0 when only warnings remain.

The wheel also installs `xbot-web-tools`, a stdio MCP worker that exposes
`web_search` and `web_fetch` for clients such as xbot_cpp. It starts without a
model or session store. The worker shares the Python browser plugin's public URL
policy, search and text extraction. For proxied page fetches, set `SOCKS_PROXY`
to a SOCKS5 proxy to preserve both the checked destination IP and HTTPS hostname.

Interactive browser tools use the optional `browser` extra. Install it in the
XBot environment, then install Chromium for that environment.

```bash
python -m pip install 'xbotv2[browser]'
python -m playwright install chromium
```

Both runtimes can exchange a saved text and tool conversation workset:

```bash
xbot session export workset.json --session <id> --data-dir ./source-data
xbot session import workset.json --workspace ./target-workspace --data-dir ./target-data
```

Import prints the new session ID. Set `--provider` during import to choose a
provider installed on the destination. The source stays intact. The file
contains the active conversation workset and model observations. Attachments,
queued inputs, approvals, and the full audit trail stay with the source data.

For live handoff on Linux, initialize an empty directory once and give both
implementations the same store path. `session list` shows the available IDs.
Either implementation can continue with an ID. The stored workspace
and provider carry forward, and `--workspace` and `--provider` override them.

```bash
xbot session init ./shared-data
xbot once --data-dir ./shared-data --provider mock "Start the release notes"
xbot session list --data-dir ./shared-data
xbot tui --data-dir ./shared-data --session <id>
xbot serve --data-dir ./shared-data --session <id>
```

The shared `main` thread supports `once`, the local terminal, and an HTTP
server scoped to one session. Text, tool history, file artifacts and input
receipts carry over. Use the original input ID to fetch an existing result
after a handoff. The store keeps one writer per session and retains complete
file contents by SHA-256. Stop the active runtime before opening the same
session in the other runtime. Use `xbot session upgrade --data-dir ./shared-data`
to enable interactive entry points on an earlier shared store. Interrupted
inputs remain in the journal for review before manual resubmission.

On a current shared store, the workspace, model, reasoning effort, and Agent
are saved when they are selected. The next runtime can restore those choices
without an intervening conversation turn. Use `session upgrade` to enable this
behavior on an earlier shared store. The receiving runtime loads the named
model and Agent from its available definitions.

On Linux, close the runtimes using the shared store, then create a verified
backup before upgrading. The destination must be a new directory outside
the source. The command publishes it once the copy passes verification.

```sh
xbot session backup ./before-upgrade --data-dir ./shared-data
xbot session upgrade --data-dir ./shared-data
```

To return to the saved state, open `./before-upgrade` with `--data-dir` and
resume the same session ID using a runtime that supports the saved format.
The backup keeps the original store format, local configuration, and recorded
workspace paths.

Run `xbot session verify --data-dir ./shared-data` before relying on a shared
store backup or after copying it. Use `--session <id>` to check one saved
session. Verification opens the shared journals and referenced files read-only,
even in a backup without lock files. It reports damaged journal lines, invalid
objects, and pending work. Close the runtime before checking an active store.

To convert a native Python data root on Linux, close its running instances and
choose a new destination. Use the C++ executable for a native C++ root.

```sh
xbot session migrate plan ./shared-data --data-dir ./old-data
xbot session migrate apply ./shared-data --data-dir ./old-data
xbot session migrate verify --data-dir ./shared-data
```

`plan` validates the migration in a temporary directory. `apply` publishes the
verified store in one step. Use `--session <id>` to transfer a single session,
or `--provider <name>` to select a provider available in the destination runtime.
Each primary thread retains its session ID. Extra main threads receive separate
IDs listed in `migration/report.json`. The backup at `migration/native` retains
the original files, including subthreads and plugin state. Both executables can
verify this backup and continue migrated main threads. To roll back, reopen the
original data directory with its native runtime.

## Configuration

Runtime data defaults to `~/.xbot` (`XBOT_DATA_DIR` / `XBOT_HOME` /
`--data-dir` override it); the workspace defaults to the startup directory;
the provider defaults to `minimax`. On first run XBotv2 seeds the global user
tree into `<data-dir>/config/plugins.yaml`, which overlays the bundled
`xcore.yaml` tree.

```text
~/.xbot/                         # default runtime data
├── config/plugins.yaml          # global user tree overlay (seeded on first run)
└── sessions/<session-id>/threads/<thread>/...

<workspace>/
├── AGENTS.md                    # workspace instructions, read per request
├── .agents/*.md                 # workspace Agent definitions
└── .xbot/plugins.yaml           # workspace plugin overlay
```

To read a provider credential from the environment when the provider is used,
set `api_key_env` to the name of its variable:

```yaml
- id: llm
  config:
    providers:
      minimax:
        api_key_env: MINIMAX_API_TOKEN
        request_timeout_seconds: 60
```

The bundled MiniMax and DeepSeek entries use this form. An explicit, nonempty
`api_key` takes precedence. Use `api_key_env` for optional provider entries.
The general `$${env:NAME}` syntax still requires the variable at configuration
load. The provider reports transport timeouts through the normal turn error
stream.

Set `OPENCODEGO_API_KEY` and select `--provider opencode-go` to use DeepSeek
V4.1 Flash through OpenCode Go. The provider's `session_header` uses the
current XBot session ID for `x-opencode-session` on each request, including
requests made after reopening the session.

Provider definitions live in the `llm` plugin's tree config; sessions,
rollout history, usage, and artifacts are stored per
thread and are resumable.

## Architecture

```mermaid
flowchart LR
    subgraph Clients
        TUI["Textual TUI"]
        WEB["Web workbench"]
        ACP["ACP adapter"]
    end
    subgraph Transport
        HTTP["HTTP/SSE API v3"]
        UDS["Unix socket"]
    end
    subgraph Application
        APP["boot + agents service"]
    end
    subgraph Loop
        ENG["agentloop Engine<br/>call model → run tools → repeat"]
        TOOLS["ToolsService + guards"]
    end
    subgraph Contracts
        CORE["core data contracts"]
    end
    subgraph Plugins
        P["permissions · sandbox · persistence · usage · skills · MCP ·<br/>agents · workspace_instructions · goal · todo · compact · browser …"]
    end
    TUI --> UDS
    WEB --> HTTP
    ACP --> UDS
    HTTP --> APP
    UDS --> APP
    APP --> ENG
    ENG --> CORE
    ENG --> TOOLS
    P -. "events + injected services" .-> ENG
```

Core never imports a plugin; plugins import the stable `XBotv2.core`
contracts and reach runtime capabilities through injected services. The
composition root (`application/`) only supplies launcher facts, mounts the
plugin tree, and asks the agents service to create the engine — it does not
build Agent internals.

## Plugins

Everything beyond the loop is a plugin: `permissions`, `sandbox`,
`permission_request` (approval), `persistence`, `usage`, `compact`,
`interactions`, `skills`, `mcp`, `agents`, `goal`, `todolist`, `browser`,
`token_manager`, `content_cache`, and `workspace_instructions` — wired by the
plugin tree in `xcore.yaml`. Workspace extensions and Agent definitions are
discovered by `workspace_instructions`, so a same-named workspace Agent
overrides built-ins and data-root definitions.

## Tool system

The `agentloop` tool service registers, guards, validates, and dispatches
tools. Tool owners capture their own invocation dependencies; the executor
never looks up permissions, sandbox, approval, or job services. Built-in
tools include the merged filesystem quartet (`read` / `edit` / `path` /
`search`), shell with background jobs, `ask_user`, `send_message`,
`request_permission`, and the subagent suite (`spawn_subagent` /
`wait_subagent` / `read_subagent` / `cancel_subagent`). Skills (SKILL.md) and
MCP servers register tools through the same registry.

## Development

```bash
uv run pytest                # XBotv2 suite (700+ tests)
uv run pytest XCore/tests -q # plugin runtime suite
PYTHONPATH=.:XCore uv run python scripts/check_architecture.py
```

Use Ruff to format changed Python files. Run `ruff format <files>` to apply the
style in `pyproject.toml` and `ruff format --check <files>` to check it.

The architecture check fails when loop/tool code crosses plugin ownership
boundaries — run it before committing refactors. Documentation starts at
[`XBotv2/docs/README.md`](XBotv2/docs/README.md), with the
[plugin system](XBotv2/docs/plugins.md), [security](XBotv2/docs/security.md),
[persistence](XBotv2/docs/persistence.md), and [HTTP API](XBotv2/docs/http-api.md)
as the short entry points. Detailed contracts and router references live in
the bundled `xbot-plugin-development` skill.

## License

No license is declared for this repository yet. Contact the maintainers
before reusing or redistributing the code.
