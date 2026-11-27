# Agents

Agents owns role definitions, the catalog, Model binding, and live
role/provider/model selection. Use `AGENT_CATALOG` and `AGENT_RUNTIME`
from `XBotv2.agents.api.contracts`.
`COLLECT_AGENT_PLUGIN_SETTINGS` lets active plugins validate their own
Markdown overrides. `AGENT_CONFIGURED` reports resolved selections.
Agents also contributes workspace `AGENTS.md` through the context hook.
Use the [product guide](../using-xbot.md) for role settings. Source-level
details are in `XBotv2/agents/doc/design.md`.
