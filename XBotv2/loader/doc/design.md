# Loader ownership

`loader/api` defines plugin trees, overlays and `ScopeLoader`; `create_loader`
is the public constructor. `loader/impl/runtime.py` imports implementation
entries and mounts declared facets. It does not construct an Engine, inspect
conversation metadata, select providers or assemble a session's services.

Every module exposes one or more ordinary functions named `mount_process`,
`mount_session`, `mount_thread`. Each declares `inject` and `provide`; `Config`
may name its Pydantic configuration model. Functions without a facet for the
current scope are skipped. A module with no facets is a configuration error.
Builtins resolve to `XBotv2.<owner>.impl.plugin`. An enabled `pip:<id>` entry
resolves a module through the installed distribution's `xbot.plugins.v1`
entry point. Duplicate names fail with distribution names. Local source
integrations may still declare an exact module or supply a plugin directory.
The installed entry-point path uses the environment's package manager and
keeps import paths intact.

Installed and built-in plugins follow the same function declaration. XCore
reads it during activation. The loader uses it to expose the configuration
schema and check service publication. The resolved module is reused within
the same runtime.

A plugin opts its thread facet into child threads by declaring
`mount_thread.supports_subagents = True`. The default is false. A guard
can also declare `mount_thread.required_in_subagents = True`. When that
guard mounted on the parent, the loader requires the same entry to
activate on the child. The flag controls mounting. Tool availability
and the effective permission and sandbox ceilings are enforced by their
owning services.

The process owns one XCore root. A business scope uses `Context.scope` and
isolates the services declared for that scope, including declarations from
disabled facets. A missing private service cannot fall through to a parent
with the same name. Publication is checked at runtime against both the facet
and enclosing scope declarations, including nested components.

A scope runs its own `ready` callbacks after the complete activation graph.
Failures remain attributed to their actual fiber, including nested initialization
events; the loader then applies the same required/optional decision. Agents
initializes its own business state from ready; session management does not call
Agent initialization.

A required import, configuration, activation, unresolved dependency or promised
service failure prevents opening and closes that new owner. Optional failures
roll back only their facet; they still cannot satisfy a required consumer.
`no_plugins` removes entries marked `optional`; it does not contain a list of
business plugin names. Child delegation policy belongs to subagents.

Use the lifecycle acceptance tests under `loader/tests` for shared roots,
concurrent openings, cancellation shielding, isolation, rollback, ownership,
closing retry, worker drain and external facet discovery.
