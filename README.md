# XBotv2

**A readable, plugin-extensible client/server agent runtime.**

XBotv2 is a Python agent runtime. AgentLoop calls the model, runs its Tools,
and manages each thread's turns. Capabilities attach through the XCore
plugin tree, typed events, and injected services.

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![Protocol](https://img.shields.io/badge/protocol-v3%20%2B%20v4-1f6feb)
![Plugin runtime](https://img.shields.io/badge/plugins-XCore-7C3AED)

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
- **Delegation and background Shell.** Jobs manages background Shell
  processes. Subagents manages independent child threads and their
  lifecycles. TUI shows child approval requests and returns decisions
  to the requesting thread.
- **Workspace-native.** Agents contributes `AGENTS.md` and resolves roles
  from `<workspace>/.agents/*.md`.
  Config applies `<workspace>/.xbot/plugins.yaml`.
- **Multiple clients, one protocol.** Textual TUI, Web workbench, terminal,
  and an Agent Client Protocol (ACP v1) adapter over the same HTTP/SSE
  (protocol v3) transport.
- **Provider-neutral adapters.** MiniMax, OpenAI, Anthropic, LM Studio, and
  Mock behind one normalized `Message` / `ModelResponse` contract.
- **Bounded conversation recovery.** The SQLite backend indexes history pages.
  Compact replaces the model working set and preserves the full transcript.
- **Built-in handbook.** Open `/xbot-plugin-development` in TUI, or ask the
  Agent about XBot. The same guide covers user workflows, runtime design,
  and plugin development.

## Quick start

```bash
# install the workspace (Python 3.11+, uv)
uv sync

# interactive TUI client, with OPENCODEGO_API_KEY set in the environment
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

### Sessions

Python starts in a fresh data directory on first use. List sessions and use an
ID to continue in the CLI or terminal client.

```sh
xbot once --data-dir ./xbot-data --provider mock "Start the release notes"
xbot session list --data-dir ./xbot-data
xbot tui --data-dir ./xbot-data --session "$SESSION_ID"
```

Use a ZIP package to export the current thread's workset and its referenced
attachments. Import creates a new session and prints its ID. Use `--provider`
on import to select a provider available on the destination.

```sh
xbot session export workset.zip --session "$SESSION_ID" --data-dir ./xbot-data
xbot session import workset.zip --workspace ./target-workspace --data-dir ./target-data
```

A thread restores its saved working set and reads older conversation records by
page. In Textual, `/recover` recalls text from a turn interrupted by service exit.
`/jobs history` shows background jobs saved in that thread and can read captured
shell output after a restart.

Read the [storage guide](XBotv2/docs/persistence.md), [compatibility policy](XBotv2/docs/compatibility.md) and [upgrade instructions](XBotv2/docs/releases.md) before changing versions.

## Configuration

Runtime data defaults to `~/.xbot` (`XBOT_DATA_DIR` / `XBOT_HOME` /
`--data-dir` override it); the workspace defaults to the startup directory;
the provider defaults to `opencode-go`. On first run XBotv2 seeds the global user
tree into `<data-dir>/config/plugins.yaml`, which overlays the bundled
`xcore.yaml` tree. The installed tree lists built-in settings and the complete
provider and model presets. Put your overrides in the global, workspace, or
session file.

```text
~/.xbot/                         # default runtime data
├── config/plugins.yaml          # global user tree overlay (seeded on first run)
├── .agents/skills/xbot-plugin-development/
├── storage/state.sqlite3
└── sessions/<session-id>/       # session configuration and artifact bodies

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

The bundled remote providers use this form. An explicit, nonempty
`api_key` takes precedence. Use `api_key_env` for optional provider entries.
The general `$${env:NAME}` syntax still requires the variable at configuration
load. The provider reports transport timeouts through the normal turn error
stream.

Set `OPENCODEGO_API_KEY` to use the default DeepSeek V4.1 Flash model through
OpenCode Go. It accepts text and images and defaults to `high` reasoning
effort. In the TUI, `/attach <path>` attaches an image to the next message,
and `/effort` shows the available levels for the current model. The generic
`$${session_id}` variable expands into the `x-opencode-session` request
header for each thread in the session, including after reopening it.

Open `/settings` or click it beneath the composer. Choose a plugin to see the
inherited values for the selected scope. Select Override to edit a value and
Reset to inherit it again. Runtime variables lists the current thread's
read-only `$${name}` values. Plugin overlay opens the YAML source. Ctrl+F
searches source, Ctrl+G reviews changes, and Ctrl+S saves. Close keeps unsaved
edits for the next `/settings`. Use `/reload` to apply saved local settings.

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
        P["permissions · sandbox · persistence · usage · skills · MCP ·<br/>agents · goal · todo · compact · browser …"]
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

The runtime mounts owners including `permissions`, `sandbox`,
`persistence`, `usage`, `compact`,
`interactions`, `skills`, `mcp`, `agents`, `goal`, `todolist`, `browser`,
and `content_cache` through the plugin tree in `xcore.yaml`. Agents owns
workspace instructions and role definitions. Config owns plugin overrides. A same-named workspace Agent
overrides built-ins and data-root definitions.

## Tool system

The `agentloop` tool service registers, guards, validates, and dispatches
tools. Tool owners capture their own invocation dependencies; the executor
never looks up permissions, sandbox, approval, or job services. Built-in
tools include `read`, `edit`, `path`, `search`, `shell`, `job`,
`ask_user`, `request_permission`, `request_sandbox_access`,
`subagent`, and `interact`. Skills and MCP register through the same
registry. Available tools depend on the active plugin tree and Agent role.
Grouped tools can be found with `discover_tools`.

## Development

```bash
uv run pytest               # XBotv2 suite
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
as entry points. The bundled [product and development handbook](XBotv2/.agents/skills/xbot-plugin-development/SKILL.md)
is available from an installed runtime. Start with [Using XBot](XBotv2/.agents/skills/xbot-plugin-development/references/using-xbot.md)
or [First plugin](XBotv2/.agents/skills/xbot-plugin-development/references/first-plugin.md).

## License

No license is declared for this repository yet. Contact the maintainers
before reusing or redistributing the code.
