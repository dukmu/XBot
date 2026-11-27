# Agents

The agents plugin owns Agent definitions, the definition catalog and each thread's selected Agent and resolved runtime configuration. `AGENT_CATALOG` and `AGENT_RUNTIME` in `api/contracts.py` expose those services; `AGENT_CONFIGURED` in `api/events.py` announces resolved selection. `api/protocol.py` defines HTTP transport models.

It depends on configuration, LLM selection, Agent loop and core domain contracts. Catalog construction reads built-in and workspace Agent definitions. Selection is thread scoped and can construct providers and update runtime state. Agentloop constructs the engine. Agents owns definition binding and selection. Built-in definitions are followed by data-root `.agents` definitions and workspace `.agents` overlays at catalog mount. An `AgentDefinition` defaults to subagent mode, inherited model routing and generation, and all tools allowed by the runtime.

Each active plugin can register a validator for its own `plugin_config` entry through `COLLECT_AGENT_PLUGIN_SETTINGS`. Agents collects the validators when a role is activated and reports unrecognised entries. Permissions and Sandbox use this hook to validate their role settings and apply them through their own policy services.

Commands and HTTP routes call the same runtime operations. `/agent` lists or selects a definition.

Agents reads the workspace root's `AGENTS.md` on each context build and
contributes it with a source marker through the AgentLoop context hook. The
role catalog continues to read `.agents/*.md` independently. Workspace
instructions are enabled by default in the normal runtime and omitted by
`--no-plugins` and the embedded core-only profile. An overlay can disable
the instructions for a normal runtime:

```yaml
- id: agents
  config:
    workspace_instructions: false
```

For Agent roles used in both runtimes, put the definition in `.agents/<name>.md` under the shared data root or the workspace. The workspace file takes precedence. Use exact tool names in `tool_policy.enabled` and inherit the model and permissions. Maya shows the global and workspace documents separately in F2.

`limits.max_turns` caps model steps per user turn, and `limits.max_tool_calls` caps attempted tool calls. Both accept positive integers or null. Calls above the remaining allowance receive a saved result with code `tool_budget_exhausted` before dispatch. When either limit is reached and another model step is needed, the runtime asks once for a status report with tools disabled. Keep `timeout_seconds` unset in portable definitions. Python reads this field as metadata and C++ requires it to inherit.

```python
from XBotv2.agents.api.contracts import AGENT_CATALOG, AGENT_RUNTIME

definition = ctx.require(AGENT_CATALOG).get("default")
selection = await ctx.require(AGENT_RUNTIME).select("default")
```

Agent Markdown parsing is shared by a process-owned cache; each thread expands runtime variables separately and keeps its own definitions. The cache has a fixed 4 MiB accounting budget and uses least-recently-used eviction. Its per-source charge is 64 times the source file's UTF-8 byte size plus the shallow Python sizes of the path, parsed result, metadata mapping and prompt. This conservative accounting is an estimate, not a measurement of the full Python heap. Files larger than the available budget are parsed without retention. A changed `(mtime_ns, size)` replaces the prior entry; a directory reload removes entries for deleted Markdown files, and process close clears the cache. Standalone loader calls without an explicitly supplied `AgentSources` do not cache. Focused tests exercise 100-byte, 7,000-byte and 100,000-byte budgets.
