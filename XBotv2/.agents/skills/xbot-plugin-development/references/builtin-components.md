# Reusing built-in components

Start with the [owner map](plugins_list.md). The public
[API map](xbot-api.md) gives the exact contract modules. Use a component
through a declared dependency in the correct scope.

- A model-facing action belongs in the normal Tool registry. Shell and
  filesystem handlers use the CoreTools executor selection and capabilities.
- A human action belongs in Commands. Keep user confirmation and Tool
  approvals in Interactions and Permissions.
- Use contextual hooks from AgentLoop for owner-attributed prompt content.
  Stable components and per-request notes have different lifetimes.
- Bind an owner schema to Persistence for durable plugin data. Use AgentLoop
  archive and artifact APIs for conversation and outputs.
- Use Jobs for a background Shell process and Subagents for delegated work
  with its own thread. Use the session API to resolve either thread's owner
  capabilities when implementing a carrier.

For examples, use the matching [extension pattern](extension-patterns.md).
