# Persistence

`PERSISTENCE` is a process-owned generic store. Bound owner
schemas define scoped records, queries and transactions. Session holds
the write lease. Plugins interpret and copy their own data. See
[storage and recovery](../session-trace.md) and the
[owner schema example](../extension-patterns.md#durable-data).
