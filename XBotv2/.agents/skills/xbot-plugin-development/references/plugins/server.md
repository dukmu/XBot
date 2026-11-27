# HTTP and SSE server

The Server owner handles listener, authentication and transport
composition. Business routes and operations are contributed by their owners.
Use `POST /hello` for negotiation and `GET /operations` to discover operations.
The package's `XBotv2/docs/http-api.md` and the running server's OpenAPI schema
describe concrete endpoints. See [client/runtime](../client-runtime.md).
