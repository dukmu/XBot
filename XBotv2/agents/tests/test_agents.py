"""Agent definition and registry contract tests."""

import os

import pytest
from XBotv2.agents.impl.builtins import BUILTIN_AGENT_DEFINITIONS
from XBotv2.agents.api.contracts import AGENT_CATALOG, AGENT_RUNTIME, AgentDefinition
from XBotv2.agents.api.protocol import WORKSPACE_AGENT_RESOURCE, WORKSPACE_AGENT_TEMPLATE
from XBotv2.agentloop.api.contracts import AllTools
from XBotv2.core.api.variables import RuntimeVariables
from XBotv2.agents.impl.catalog import AgentCatalog
from XBotv2.agents.impl.loader import load_definition
from XBotv2.config.api.resources import CONFIG_RESOURCES
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.core.api.file_io import lock_text_document
from XBotv2.tests.runtime import thread_scope


@pytest.mark.asyncio
async def test_agent_editor_uses_shared_settings_and_rejects_same_stat_edit(tmp_path):
    settings = tmp_path / "shared"
    source = settings / ".agents" / "reviewer.md"
    source.parent.mkdir(parents=True)
    original = "---\r\ndescription: First reviewer\r\n---\r\nReview the work.\r\n"
    source.write_bytes(original.encode())
    paths = RuntimePaths(tmp_path / "projection", settings_root=settings)
    scope = await thread_scope(paths=paths, llm_override=MockLLM(), selected_agent="reviewer")
    try:
        resources = scope.root.require(CONFIG_RESOURCES)
        draft = await resources.read(scope, "agent:reviewer", "global")
        assert draft.content == original
        replacement = draft.model_copy(update={"content": original.replace("First", "Third")})
        with lock_text_document(source), pytest.raises(FileExistsError, match="in use"):
            await resources.save(scope, replacement)

        stat = source.stat()
        external_edit = original.replace("First", "Other")
        source.write_bytes(external_edit.encode())
        os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        with pytest.raises(FileExistsError, match="changed on disk"):
            await resources.save(scope, replacement)
        assert source.read_bytes() == external_edit.encode()

        current = await resources.read(scope, "agent:reviewer", "global")
        saved = await resources.save(scope, replacement.model_copy(update={"revision": current.revision}))
        assert source.read_bytes() == replacement.content.encode()
        assert saved.content == replacement.content
        assert scope.require(AGENT_CATALOG).get("reviewer").description == "Third reviewer"
    finally:
        await scope.root.close()


@pytest.mark.asyncio
async def test_workspace_agent_draft_validates_and_never_overwrites_a_new_file(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    scope = await thread_scope(paths=RuntimePaths(tmp_path / "data"), workspace_root=workspace,
                               llm_override=MockLLM())
    try:
        resources = scope.root.require(CONFIG_RESOURCES)
        key = WORKSPACE_AGENT_RESOURCE + "release-review"
        file = workspace / ".agents/release-review.md"
        original = await resources.read(scope, key, "workspace")
        assert original.revision == "missing" and original.source == str(file)
        assert not file.parent.exists()
        draft = original.model_copy(update={"content": WORKSPACE_AGENT_TEMPLATE})
        assert await resources.validate(scope, draft) == original
        invalid = draft.model_copy(update={"content": WORKSPACE_AGENT_TEMPLATE.replace("mode: all", "mode: wrong")})
        with pytest.raises(ValueError):
            await resources.save(scope, invalid)
        assert not file.exists()
        file.parent.mkdir(exist_ok=True)
        competing = WORKSPACE_AGENT_TEMPLATE.replace("Review workspace material", "Another editor")
        file.write_text(competing)
        with pytest.raises(FileExistsError, match="changed on disk"):
            await resources.save(scope, draft)
        assert file.read_text() == competing
        second = await resources.read(scope, WORKSPACE_AGENT_RESOURCE + "handoff", "workspace")
        saved = await resources.save(scope, second.model_copy(update={"content": WORKSPACE_AGENT_TEMPLATE}))
        assert saved.revision != "missing"
        assert scope.require(AGENT_CATALOG).get("handoff").tool_policy.enabled == ("read",)
        selected = await scope.require(AGENT_RUNTIME).select("handoff")
        assert selected.active == "handoff"
    finally:
        await scope.root.close()


def test_agent_definition_requires_stable_name_and_description():
    with pytest.raises(ValueError, match="description"):
        AgentDefinition(name="reviewer", description="")
    with pytest.raises(ValueError, match="name"):
        AgentDefinition(name="bad/name", description="Review code")


def test_catalog_enforces_name_ownership():
    catalog = AgentCatalog(ownership="caller")
    definition = AgentDefinition(name="reviewer", description="Review code")

    assert catalog.register(definition) == "reviewer"
    with pytest.raises(ValueError, match="already registered"):
        catalog.register(definition)
    assert catalog.get("reviewer") is definition
    assert catalog.unregister_owned("other") == []
    assert catalog.unregister_owned("unknown", overlay=False) == ["reviewer"]


def test_catalog_workspace_overlay_replaces_and_restores_base():
    catalog = AgentCatalog(ownership="caller")
    base = AgentDefinition(name="reviewer", description="Base reviewer")
    overlay = AgentDefinition(name="reviewer", description="Workspace reviewer")

    catalog.register(base)
    catalog.register(overlay, overlay=True)

    assert catalog.get("reviewer") is overlay
    assert catalog.definitions() == (overlay,)
    # Unloading the overlay reveals the untouched base definition.
    assert catalog.unregister_owned("unknown") == ["reviewer"]
    assert catalog.get("reviewer") is base
    assert catalog.unregister_owned("unknown", overlay=False) == ["reviewer"]
    assert catalog.get("reviewer") is None


def test_catalog_base_unload_keeps_workspace_overlay():
    catalog = AgentCatalog(ownership="caller")
    base = AgentDefinition(name="reviewer", description="Base reviewer")
    overlay = AgentDefinition(name="reviewer", description="Workspace reviewer")

    catalog.register(base)
    catalog.register(overlay, overlay=True)

    # Removing the base owner leaves the independent workspace overlay.
    assert catalog.unregister_owned("unknown", overlay=False) == ["reviewer"]
    assert catalog.get("reviewer") is overlay
    assert catalog.unregister_owned("unknown") == ["reviewer"]
    assert catalog.get("reviewer") is None


def test_catalog_layer_rejects_duplicate_names():
    catalog = AgentCatalog(ownership="caller")
    catalog.register(AgentDefinition(name="worker", description="Worker"))
    with pytest.raises(ValueError, match="already registered"):
        catalog.register(AgentDefinition(name="worker", description="Other"))


def test_builtin_agents_cover_default_and_explorer():
    by_name = {definition.name: definition for definition in BUILTIN_AGENT_DEFINITIONS}
    assert set(by_name) == {"default", "Explorer"}
    assert by_name["default"].mode == "all"
    assert by_name["Explorer"].mode == "all"


def test_builtin_explorer_definition_is_read_only():
    definition = next(
        item for item in BUILTIN_AGENT_DEFINITIONS if item.name == "Explorer"
    )

    assert definition.mode == "all"
    assert definition.tool_policy.enabled == ("read", "search")


def test_builtin_default_definition_is_primary_capable():
    definition = next(
        item for item in BUILTIN_AGENT_DEFINITIONS if item.name == "default"
    )

    assert definition.name == "default"
    assert definition.mode == "all"
    assert isinstance(definition.tool_policy.enabled, AllTools)


def test_agent_frontmatter_expands_plugin_config_before_owner_validation(tmp_path):
    path = tmp_path / "reviewer.md"
    path.write_text(
        "---\n"
        "description: Reviewer\n"
        "plugin_config:\n"
        "  permissions:\n"
        "    paths:\n"
        "      resources:\n"
        "        - path: '$${workspace}/review'\n"
        "          access: readonly\n"
        "---\n"
        "```var\n"
        "${tool_results}\n"
        "```\n",
        encoding="utf-8",
    )
    variables = RuntimeVariables({
        "workspace": tmp_path / "workspace",
        "tool_results": tmp_path / "state" / "artifacts" / "tool_results",
    })

    definition = load_definition(path, variables)

    assert definition.prompt == str(tmp_path / "state/artifacts/tool_results")
    resources = definition.plugin_config["permissions"]["paths"]["resources"]
    assert resources[0]["path"] == f"{tmp_path}/workspace/review"


def test_sources_share_unexpanded_data_and_invalidate(tmp_path, monkeypatch):
    from XBotv2.agents.impl import loader

    path = tmp_path / "worker.md"
    path.write_text(
        '---\ndescription: "Worker $${thread_id}"\n---\n'
        '```var\n${thread_id}\n```\n', encoding="utf-8"
    )
    sources = loader.AgentSources(max_bytes=100_000)
    original = loader._parse_source
    calls = []

    def parse(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(loader, "_parse_source", parse)
    first = AgentCatalog(ownership="caller", sources=sources)
    second = AgentCatalog(ownership="caller", sources=sources)
    first.register_markdown(tmp_path, variables=RuntimeVariables({"thread_id": "one"}))
    second.register_markdown(tmp_path, variables=RuntimeVariables({"thread_id": "two"}))
    assert len(calls) == 1
    assert (first.get("worker").description, first.get("worker").prompt) == ("Worker one", "one")
    assert (second.get("worker").description, second.get("worker").prompt) == ("Worker two", "two")
    path.write_text('---\ndescription: Changed\n---\nNew text\n', encoding="utf-8")
    assert loader.load_definition(path, sources=sources).description == "Changed"
    assert len(calls) == 2 and len(sources._entries) == 1
    path.unlink()
    assert loader.load_definitions(tmp_path, sources=sources) == []
    assert not sources._entries
    assert first.get("worker").prompt == "one"


def test_source_cache_budget_and_uncached_callers(tmp_path, monkeypatch):
    from XBotv2.agents.impl import loader

    a, b = (tmp_path / f"{name}.md" for name in ("a", "b"))
    for path in (a, b):
        path.write_text('---\ndescription: Worker\n---\n' + 'x' * 50, encoding="utf-8")
    original = loader._parse_source
    calls = []

    def parse(path):
        calls.append(path)
        return original(path)

    monkeypatch.setattr(loader, "_parse_source", parse)
    sources = loader.AgentSources(max_bytes=7_000)
    loader.load_definition(a, sources=sources)
    loader.load_definition(b, sources=sources)
    loader.load_definition(a, sources=sources)
    assert calls == [a, b, a]
    tiny = loader.AgentSources(max_bytes=100)
    loader.load_definition(a, sources=tiny)
    loader.load_definition(a, sources=tiny)
    loader.load_definition(a)
    loader.load_definition(a)
    assert calls == [a, b, a, a, a, a, a]
    assert not tiny._entries


async def test_process_close_releases_source_cache(tmp_path):
    from xcore.api.context import Context
    from XBotv2.agents.impl.loader import load_definition
    from XBotv2.agents.impl.plugin import _AGENT_SOURCES, mount_process

    root = Context()
    root.set("runtime_paths", RuntimePaths(tmp_path))
    root.plugin(mount_process.definition)
    await root.start()
    sources = root.require(_AGENT_SOURCES)
    for expected in BUILTIN_AGENT_DEFINITIONS:
        assert load_definition(tmp_path / ".agents" / f"{expected.name}.md") == expected
    path = tmp_path / "worker.md"
    path.write_text('---\ndescription: Worker\n---\nPrompt', encoding="utf-8")
    load_definition(path, sources=sources)
    assert sources._entries
    await root.close()
    assert not sources._entries


async def test_global_roles_install_once_and_allow_workspace_override(tmp_path):
    settings = tmp_path / "shared"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    paths = RuntimePaths(tmp_path / "data", settings_root=settings)

    async def role(session):
        scope = await thread_scope(paths=paths, workspace_root=workspace, session_id=session, llm_override=MockLLM())
        try:
            return scope.require(AGENT_CATALOG).get("default").prompt
        finally:
            await scope.root.close()

    assert await role("fresh")
    directory = settings / ".agents"
    default = directory / "default.md"
    explorer = directory / "Explorer.md"
    assert explorer.is_file()
    explorer.unlink()
    original = "---\ndescription: My default\nmode: all\n---\nGlobal preference."
    default.write_text(original)
    assert await role("custom") == "Global preference."
    assert explorer.is_file()
    (workspace / ".agents").mkdir()
    (workspace / ".agents/default.md").write_text(original.replace("Global", "Workspace"))
    assert await role("project") == "Workspace preference."
    assert default.read_text() == original
