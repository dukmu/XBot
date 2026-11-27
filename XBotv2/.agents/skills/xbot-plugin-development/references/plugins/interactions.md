# Interactions

Use `INTERACTIONS` for typed user input and `CLIENT_EVENTS` for
notices and live client requests. Waiters belong to the requesting thread.
Permissions owns the policy and approval types. Its human decisions use
the same interaction path. Session clients can list pending requests from
active threads and then respond to the originating thread. See
[client interaction behavior](../client-runtime.md#typed-interactions).
