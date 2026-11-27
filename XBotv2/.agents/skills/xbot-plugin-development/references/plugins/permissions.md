# Permissions

Permissions owns Tool authorization and approval. A Tool guard
returns allow, ask or deny. Explicit denies survive approvals. Child checks
compose with the parent chain. A human grant can satisfy an inherited ask
within the child's scope. Matching one-use grants are consumed at the
authorization boundary. A session grant is stored by Permissions for its
owning thread. `request_permission` asks for a future Tool rule. It shares
the approval service with concrete Tool asks.

## YAML configuration and variable expansion

Match Tool names and supported parameters with bounded full-match regexes.
The `path_scope` pattern checks supported resolved paths. Runtime variables
use the double-dollar form `$${workspace}` in YAML. Values are expanded
verbatim, so account for regex metacharacters when writing a pattern.
See `XBotv2/permissions/doc/configuration.md` for the owner examples and
[Sandbox](sandbox.md) for filesystem boundaries.
