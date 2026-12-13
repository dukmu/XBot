# ACP carrier

## Plugin contract

### Loading and configuration

Tree ID `acp` loads `acp_plugin` in the ACP process profile. `ACPConfig` accepts provider, plugin toggle and Agent selection as launch defaults.

### Public surfaces and ownership

`ACP_SERVER` and `ACPLaunch` expose the stdio carrier. Session, AgentLoop and Interactions remain authoritative for identity, turns and decisions.

### Events and failure behavior

ACP translates owner turn and permission events to protocol notifications and forwards replies through the original interaction scope. Connection close drains active request handlers.

### Model context and cache

An ACP prompt becomes a normal scoped human input after translation. Notification display and capability discovery add no prompt text. The active Agent and provider determine the request.

### State and lifecycle

The process owns the connection and prompt tasks. Saved history and execution state remain in the shared session data, so stdio disconnect does not change durable ownership.

### Verification

Use `tests/acp/test_adapter.py` for resume, typed prompt results, and permission response routing.

The ACP plugin adapts ACP stdio requests and notifications to existing XBot session, Agent, command and interaction APIs. `api/contracts.py` declares `ACPLaunch`: provider name, plugin toggle, selected Agent and an optional provider override. The implementation maps events and starts the stdio carrier.

It depends on the ACP SDK and existing session and interaction owners. The adapter tracks active prompt and connection resources; session history, thread state and interactions remain with their owners. Running the carrier reads stdin, writes stdout, and opens and closes the application context. For example, a launch with `provider_name=None` uses the configured default provider; `selected_agent` can select an Agent.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`provider_name` and `selected_agent` provide startup defaults. With null
values, ACP uses normal runtime selection. `no_plugins` excludes optional
Agent plugins from ACP sessions. Start the carrier with `xbot acp`.

```yaml
plugins:
- id: acp
  config:
    provider_name: null
    no_plugins: false
    selected_agent: null
```
