# Built-in owner references

Each page records an owner's responsibilities and current public entry
points. For exact schemas, use the running server's OpenAPI document or
the installed `XBotv2/docs/http-api.md`. Owner source and applicable
design docs can be located with `importlib.resources.files("XBotv2")`.
[Runtime architecture](../xbot-architecture.md) · [Public API map](../xbot-api.md)

## Plugin packages

| Plugin | Page |
|---|---|
| `config` | [config.md](config.md) |
| `persistence` | [persistence.md](persistence.md) |
| `usage` | [usage.md](usage.md) |
| `agents` | [agents.md](agents.md) |
| `session` | [session.md](session.md) |
| `jobs` | [jobs.md](jobs.md) |
| `commands` | [commands.md](commands.md) |
| `llm` | [llm.md](llm.md) |
| `agentloop` | [AgentLoop](agentloop.md), [context hooks](context-builder.md) |
| `prompts` | [prompts.md](prompts.md) |
| `sandbox` | [sandbox.md](sandbox.md) |
| `permissions` | [permissions.md](permissions.md) |
| `coretools` | [coretools.md](coretools.md) |
| `subagents` | [subagents.md](subagents.md) |
| `goal` | [goal.md](goal.md) |
| `teams` | [team.md](team.md) |
| `todolist` | [todolist.md](todolist.md) |
| `skills` | [skills.md](skills.md) |
| `mcp_plugin` (name `mcp_plugin`) | [mcp-plugin.md](mcp-plugin.md) |
| `content_cache` (name `content_cache`) | [content-cache.md](content-cache.md) |
| `compact` | [compact.md](compact.md) |
| `browser` | [browser.md](browser.md) |
| `token_manager` (name `token_manager`) | [token-manager.md](token-manager.md) |
| `workspace_instructions` (name `workspace_instructions`) | [workspace-instructions.md](workspace-instructions.md) |
| `caption` | [caption.md](caption.md) |
| `interactions` | [interactions.md](interactions.md) |

## Client-profile plugin packages

These entries belong to the `client` carrier profile (`load_client_tree`), the
local client-plugin composition. They are not Agent, server, or ACP plugins.

| Plugin | Page |
|---|---|
| `client_transport` | [client-transport.md](client-transport.md) |
| `tui` (Textual terminal client) | [client-runtime.md](../client-runtime.md) |

## Carrier-only plugin packages

| Plugin | Page |
|---|---|
| `workspaces` | [process-workspaces.md](process-workspaces.md) |
| `acp` (name `acp_plugin`) | [acp-plugin.md](acp-plugin.md) |
| `server` | [server.md](server.md) |

## Detailed facets

These pages describe substantial facets of the plugin above them; they are
not separate tree entries or plugin packages:

| Owner | Facet pages |
|---|---|
| `agents` | [catalog](agent-catalog.md), [runtime](agents.md), [HTTP](server-routes-agents.md) |
| `agentloop` | [Tool service](tools.md) |
| `llm` | [commands](llm-commands.md), [HTTP](server-routes-llm.md) |
| `persistence` | [process reader](process-persistence.md) |
| `session` | [process manager](process-sessions.md), [HTTP](server-routes-session.md) |
| `server` | [core HTTP](server-routes-core.md) |
| `workspaces` | [HTTP](server-routes-workspaces.md) |
| `jobs` | [HTTP](server-routes-jobs.md) |
| `config` | [HTTP](server-routes-config.md) |
