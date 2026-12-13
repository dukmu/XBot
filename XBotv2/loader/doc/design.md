# Loader ownership

`loader/api` defines plugin trees, overlays and `ScopeLoader`; `create_loader`
is the public constructor. `loader/impl/runtime.py` imports implementation
entries and mounts declared facets. It does not construct an Engine, inspect
conversation metadata, select providers or assemble a session's services.

A module exports `mount_process`, `mount_session`, or `mount_thread`. Declare
each with `@facet` from `XBotv2.loader.api.facets`. Its `inject`, `optional`,
`provide`, and `config` arguments describe required services, optional
services, exports, and the Pydantic config schema. Absent scopes are skipped.
A module with no facets is a configuration error.
Builtins resolve to `XBotv2.<owner>.impl.plugin`. An enabled `pip:<id>` entry
resolves a module through the installed distribution's `xbot.plugins.v1`
entry point. Duplicate names fail with distribution names. Local source
integrations may still declare an exact module or supply a plugin directory.
The installed entry-point path uses the environment's package manager and
keeps import paths intact.

Installed functions with explicit `inject` and `provide` attributes are
normalized through the same loader. Discovery resolves each facet once per
runtime. Scope creation, settings schemas, and mount verification reuse that
definition. Launch overrides apply before filtering profiles. Process
`server` and `acp` also include the `agent` process facets they host.

A plugin opts its thread facet into child threads by declaring
`@facet(supports_subagents=True)`. The default is false. A guard
can also declare `required_in_subagents=True`. When that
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

## Configuration files

XBot starts with the bundled `xcore.yaml`. Place overrides in
`<data-dir>/config/plugins.yaml` for all workspaces, in
`<workspace>/.xbot/plugins.yaml` for a project, or in
`<data-dir>/sessions/<session-id>/config.yaml` for one saved session.
Later layers win. Mappings merge recursively and scalars and lists replace
the earlier value. Supply only the changed keys when overriding a built-in
entry. For new plugins supply both `id` and `name`. A layer can disable an
optional declaration with `disabled: true`.

Use this complete workspace overlay to set a write boundary:

```yaml
plugins:
  - id: permissions
    config:
      paths:
        resources:
          - path: "$${workspace}/fixtures"
            access: readonly
  - id: sandbox
    config:
      enabled: true
      network: false
```

Each plugin's design or configuration page contains a standalone overlay.
Merge entries by `id` when copying examples into an existing file. The
loader expands `$${env:NAME}` from the runtime environment and resolves
variables such as `$${workspace}` and `$${session_id}` for the active
scope. Use `/settings` to choose the global, workspace or session layer
and inspect the schema. Process-only changes take effect at restart.
