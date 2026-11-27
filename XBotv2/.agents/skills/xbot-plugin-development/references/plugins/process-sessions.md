# Session manager

`SESSIONS` manages the live identity and owner scopes. Open returns a
Context. Locate resolves an active thread, and catalog APIs also describe
inactive threads. A session holds its writer lease until the last owner
drains. Reusing a child wakes that child on demand. See
[architecture](../xbot-architecture.md) and [session routes](server-routes-session.md).
