# HTTP server carrier

## Plugin contract

### Loading and configuration

Tree `server` mounts a process FastAPI carrier in the server profile. It requires runtime logging. Listener bind options belong to the launcher.

### Public surfaces and ownership

Public `contribute_router` and the operation catalog mount owner APIs. `HTTP_LISTENER` manages serving and pre-stop. Duplicate routes are rejected by the carrier.

### Events and failure behavior

`REGISTER_ROUTE` and `REGISTER_OPERATIONS` accept typed contributions on the process scope. The public contribution helpers await first-result dispatch. Teardown removes the routes with their declaring fiber.

### Model context and cache

HTTP/SSE serializes owner requests and events. Reads, health checks and history replay do not generate model input. The input route delegates submission to AgentLoop.

### State and lifecycle

The carrier owns listening sockets, application routes and runtime lifecycle only. Owners retain their state and buffers. Stop drains serving before releasing resources.

### Verification

Use `tests/core/test_server_plugin.py` for listener and route lifecycle and `tests/integration/test_http_transport.py` for owner operation errors.

The server owns the FastAPI application and its contributed routes. `api/contracts.py` declares `RouteContribution`, `REGISTER_ROUTE`, `QUERY_STATUS` and `contribute_router`. A plugin calls `await contribute_router(ctx, owner="example.http", router=router)` to mount routes for its XCore fiber; disposal removes the contribution. `QUERY_STATUS` obtains the session owner's health projection.

The carrier depends on XCore events and FastAPI, and does not own session or Agent state. It retains the application, route registrations and process start time; registering routes mutates the application and installs disposable exception handlers. It has no plugin-specific configuration. The implementation rejects duplicate routes or handlers and provides `/health` and `/hello`.

## Complete configuration example

Paste this overlay into the applicable [configuration file](../../loader/doc/design.md#configuration-files).

Set the bind address, port or Unix socket on the launcher, for example
`xbot serve --bind 127.0.0.1 --port 8000`. The server plugin exposes no YAML
config keys.

```yaml
plugins:
- id: server
  disabled: false
```
