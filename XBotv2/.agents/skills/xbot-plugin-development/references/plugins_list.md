# Built-in owner quick reference

The tree in `XBotv2/xcore.yaml` describes entry IDs, module names, profiles,
and optional entries. Service names are declared by their owners. Look up
the active tool or command catalog for the actual thread.

| Owner | Responsibility and entry points |
|---|---|
| AgentLoop | `AGENT_LOOP`, `TOOLS`, `ARCHIVE`, context building, inbox, turn execution |
| Agents | `AGENT_CATALOG`, `AGENT_RUNTIME`, Markdown roles and resolved model choice |
| Session | `SESSIONS`, `THREAD_INFO`, `THREAD_EVENTS`, identity and lifecycle |
| Config | `SETTINGS`, plugin overlays and editable configuration resources |
| LLM | `LLM`, `MODEL`, provider adapters and catalog |
| Persistence | `PERSISTENCE`, owner schemas, scoped transactions, indexing, leases |
| CoreTools | filesystem and Shell Tools, filesystem/Shell executor selection, network authorization |
| Permissions and Sandbox | Tool permission checks and approvals, filesystem/process/network enforcement |
| Interactions | typed questions, notices and live request receipts |
| Commands | human slash command registry |
| Subagents | delegated threads, Tool controls and public operations |
| Jobs | background Shell execution and saved output |
| Usage and Token Manager | usage counters, current request measurements and token estimation |
| Compact and Content Cache | working-set summaries and artifact-backed context content |
| Goal, Todo, Team | durable objectives, task checklists and collaboration boards |
| Skills, Prompts, Workspace Instructions, MCP | scoped prompt/tool contributions |
| Browser | public Web search/fetch and optional isolated interactive browser |
| Workspaces, Server, ACP, Client Transport and TUI | session catalog, carrier services and client projection |

Read a [specific owner reference](plugins/README.md) for its scope and public
surface, or the [public API map](xbot-api.md) for import locations.
