# CoreTools

CoreTools is a core owner of `read`, `edit`, `path`, `search` and
`shell`. It declares filesystem and Shell executor selection and network
authorization in `XBotv2.coretools.api.execution`. Register tool effects
through the standard registry. Sandbox and Jobs use these capabilities
at their appropriate boundaries. See [tool dispatch](tools.md).
