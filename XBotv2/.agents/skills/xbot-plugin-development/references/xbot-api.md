# XBot public API map

Import the responsible owner's public contract. Exact signatures are in
the installed package or source checkout.

| Need | Public module | Entry points |
|---|---|---|
| Tool declarations and result types | `XBotv2.core.api.tools` | `Tool`, `ToolCall`, `ToolOutcome`, `succeeded_text` |
| Agent execution, inbox, registration | `XBotv2.agentloop.api.contracts` | `AGENT_LOOP`, `INBOX`, `TOOLS` |
| Prompt components and context hooks | `XBotv2.agentloop.api.context`, `.context_events` | `CONTEXT_BUILDER`, `InlinePromptComponent`, `RequestNote`, `CONTEXT_COMPONENTS_BUILT` |
| Agent lifecycle and model request stages | `XBotv2.agentloop.api.events` | `THREAD_INITIALIZED`, `Events`, `SHORT_CIRCUIT_EVENTS` |
| Session and thread identities and lifecycle | `XBotv2.session.api.contracts` | `SESSIONS`, `THREAD_INFO`, `THREAD_EVENTS`, `OpenSession`, `OpenThread` |
| Session writer scope and fork hooks | `XBotv2.session.api.storage` | `SESSION_LEASE`, `THREAD_REPOSITORY` |
| Conversation archive and artifact references | `XBotv2.agentloop.api.storage`, `XBotv2.core.api.artifacts` | `ARCHIVE`, `ArtifactStorePort`, `ArtifactRef` |
| Agent roles and runtime selection | `XBotv2.agents.api.contracts`, `.events` | `AGENT_CATALOG`, `AGENT_RUNTIME`, `COLLECT_AGENT_PLUGIN_SETTINGS` |
| Provider and model selection | `XBotv2.llm.api.contracts` | `LLM`, `MODEL`, `ProviderCatalog`, `ModelPort` |
| Normalized requests and streams | `XBotv2.core.api.provider`, `.stream` | `ModelRequest`, `ToolSchema`, `ModelStreamEvent` |
| Commands | `XBotv2.commands.api.contracts` | `COMMANDS`, `Command`, `CommandResult` |
| Runtime client notifications | `XBotv2.agentloop.api.events`, `XBotv2.interactions.api.models` | `RUNTIME_EVENT`, `RuntimeEvent`, `ClientNotice` |
| Usage and status | `XBotv2.usage.api.service`, `XBotv2.session.api.events` | `USAGE`, `COLLECT_STATUS_SLOTS` |
| Permissions and Sandbox | `XBotv2.permissions.api.models`, `.approvals`, `XBotv2.sandbox.api.models` | `PERMISSIONS`, `APPROVAL`, `request_decision`, `SANDBOX` |
| Typed questions and client notices | `XBotv2.interactions.api.contracts`, `.models`, `.protocol` | `INTERACTIONS`, `CLIENT_EVENTS`, `UserInputRequest`, `PendingSessionInteractions` |
| Durable plugin data | `XBotv2.persistence.api.contracts`, `XBotv2.persistence.api.orm` | `PERSISTENCE`, `Record`, `Models`, `Repository`, `PageRequest` |
| Configuration and loader | `XBotv2.config.api.contracts`, `.events`, `XBotv2.loader.api.service` | `SETTINGS`, `PLUGIN_CONFIG_CHANGED`, `LOADER`, `create_loader` |
| Python client and terminal carrier | `XBotv2.client`, `XBotv2.tui.api.service` | `XBotClient`, `TerminalClient`, `TERMINAL_CLIENT` |

`Tool.from_function` derives the provider schema from a typed callable.
A keyword-only `ToolInvocation` argument can receive the canonical assistant message and call IDs
without entering the model schema. Return a typed Tool outcome. Register
through `TOOLS` and use the standard guards and dispatch.

A provider adapter implements the `ModelPort` stream contract. It yields
incremental text, reasoning, and tool-call events, then a terminal outcome.
Normalize provider errors and retries inside the adapter. Clients use the
owner wire models from `api/protocol.py` and standard HTTP/SSE boundaries.

Use service methods within an already composed runtime. Use typed events for
decoupled observations and declared lifecycle hooks. The operation catalog
exposes owner operations on the public transport. See
[extension examples](extension-patterns.md) and [client behavior](client-runtime.md).
