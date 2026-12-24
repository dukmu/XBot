# MCP plugin

## Plugin contract

### Loading and configuration

Tree `mcp_plugin` is optional and supports eligible child threads. `MCPConfig.servers` defaults to an empty map. An entry defaults to enabled and non-required.

### Public surfaces and ownership

MCP's discovered actions register through `TOOLS`, with per-server namespaces and normal authorization. Supported sampling and elicitation use the active model and interaction owners.

### Events and failure behavior

Connects at `THREAD_INITIALIZED` and drains at `SESSION_CLOSE` or `pre_stop`. Required connection failure aborts initialization. Optional server failures surface as warnings or status.

### Model context and cache

MCP Tool schemas are model input when their role/group permits them. Search appends results. A reconnect that changes the catalog can affect future references. Sampling is an auxiliary model request with separate usage.

### State and lifecycle

Transport clients, registered actions and pending callbacks live in the thread facet. All are removed on teardown. External server state remains owned by that server.

### Verification

Use `mcp_plugin/tests/test_mcp.py` to test connection failure, Tool calls, sampling and disposal. Verify denied calls cannot skip the standard guards.

The MCP plugin connects configured servers, discovers their Tools, and registers
those Tools and supported resource, prompt and completion bridges through the
standard Tool service. It depends on Tools, the model, interactions, session,
usage and loop state. Sampling and elicitation callbacks use the existing model
and interaction services. Calls pass the ordinary guards; registration does not
grant permissions.

`MCPConfig.servers` defaults to an empty mapping. Each `MCPServerConfig`
defaults to `enabled=true` and `required=false` and accepts transport-specific
options. Configuration is applied before connections are opened at application
initialization. For example:

```yaml
- id: mcp_plugin
  name: mcp_plugin
  config:
    servers:
      files:
        command: ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/tmp"]
        required: false
```

The default local transport uses `command`, optional `env`, `cwd` and
`log_path`; `type: remote` uses `url`, optional `headers` and
`terminate_on_close` (default true). The timeout defaults to 30 seconds and
covers transport opening, initialization, and tool discovery together. Up to
four servers connect concurrently. Tools register in configuration order after
discovery. Each connection owns its transport through shutdown. Stderr
may be appended to `log_path`. The SDK owns stdio and streamable HTTP transport
behavior; server tool schemas are validated before registration.

Server Tools are named `mcp__<server>__<tool>` and owned under the
`mcp:<server>` namespace. Supported bridges use the same namespace with
`protocol_resources`, `protocol_prompts` and `protocol_complete` suffixes.
Connections, status and registrations are runtime state. Initialization failure
rolls back that server. An optional server failure adds `warning(mcp)` to the
thread status, with connection details in the service log. A required server
failure rolls back all connected servers and stops initialization. Unregistration
checks Tool identity before removing a name. Session
close disconnects servers and removes registrations. The plugin has no slash
commands or persisted conversation state. Public config models and the plugin
identifier are in `api/models.py`; client, callbacks and handlers are in `impl/`.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

`servers` maps a local name to a connection declaration. The complete
default example opens no connections. The local and streamable HTTP
examples below declare usable transports. `enabled` and `required` control
connection and failure behavior independently.

```yaml
plugins:
- id: mcp_plugin
  config:
    servers: {}
```

### Connect a Streamable HTTP server

Use a Streamable HTTP endpoint you operate. Set the bearer token in the XBot server environment.


```yaml
plugins:
- id: mcp_plugin
  config:
    servers:
      docs:
        type: remote
        url: http://127.0.0.1:8765/mcp
        enabled: true
        required: false
        headers:
          Authorization: Bearer $${env:XBOT_MCP_DOCS_TOKEN}
        terminate_on_close: true
```
