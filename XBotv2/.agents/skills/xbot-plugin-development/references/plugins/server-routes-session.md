# Session and thread HTTP

Use the `/sessions` catalog and the explicit session/thread pair for
lifecycle. Fetch `messages`, `display-messages`, or `trajectory` for the
corresponding paged read model. Use the `queue` resource for pending inputs
and `events` for replay and live SSE. The Session and AgentLoop owners supply
those endpoints.

For live approvals, use the session's `/interactions/pending` and respond
through the original thread. Use the thread snapshot and returned event cursor
to resume after replay expiry.
[Client/runtime](../client-runtime.md) · [Session storage](../session-trace.md)
