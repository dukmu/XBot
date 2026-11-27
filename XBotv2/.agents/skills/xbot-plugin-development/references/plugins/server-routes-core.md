# Core HTTP

Use `GET /health` for readiness and `POST /hello` for protocol negotiation.
Use `GET /operations` to discover callable owner operations and
`POST /operations` with an operation ID and its typed request. The running
carrier publishes its concrete resource routes through OpenAPI. The Python
client handles the standard handshake and errors.
