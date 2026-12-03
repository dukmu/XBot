"""Generic plugin configuration catalog behavior."""

from __future__ import annotations

import pytest
from functools import partial
from XBotv2.loader.impl.runtime import Loader
from XBotv2.config.api.contracts import PatchPluginConfig
from XBotv2.config.impl.plugin_catalog import (
    PluginConfigConflict,
    plugin_config_catalog as _catalog,
    prepare_plugin_config,
    write_overlay_document,
)
from XBotv2.config.impl.seed import ensure_initial_config
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.compact.api.contracts import CompactConfig
from XBotv2.llm.api.contracts import ModelConfig, ProviderConfig
from XBotv2.loader.api.contracts import PluginTree
from XBotv2.loader.api.tree import DEFAULT_TREE

loader = Loader()
plugin_config_catalog = partial(_catalog, loader=loader)


def write_fixture_config(paths, workspace, plugin_id, patch, session_id=None):
    draft = prepare_plugin_config(paths, workspace, plugin_id, patch, session_id, loader=loader)
    write_overlay_document(paths, workspace, draft, session_id)
    return plugin_config_catalog(paths, workspace, patch.scope, session_id)


def test_catalog_exposes_declared_schema_without_plugin_specific_rules(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ensure_initial_config(paths)

    catalog = plugin_config_catalog(paths, workspace, "global")
    compact = next(item for item in catalog.plugins if item.plugin_id == "compact")

    assert compact.editable is True
    assert compact.config_schema == CompactConfig.model_json_schema(mode="serialization")
    llm = next(item for item in catalog.plugins if item.plugin_id == "llm")
    assert llm.editable is True
    assert llm.config_schema["properties"]["providers"]["type"] == "object"


def test_catalog_uses_one_overlay_revision_even_if_file_changes(tmp_path, monkeypatch):
    from hashlib import sha256
    from XBotv2.config.impl import plugin_catalog as catalog_module

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    ensure_initial_config(paths)
    overlay = paths.config_dir / "plugins.yaml"
    original = b"- id: compact\n  config: {keep_recent_turns: 2}\n"
    overlay.write_bytes(original)
    read_overlay = catalog_module.read_overlay_file

    def replace_during_read(path, scope):
        document = read_overlay(path, scope)
        assert path == overlay
        overlay.write_text("- id: compact\n  config: {keep_recent_turns: 3}\n")
        return document

    monkeypatch.setattr(catalog_module, "read_overlay_file", replace_during_read)
    catalog = plugin_config_catalog(paths, tmp_path, "global")
    compact = next(item for item in catalog.plugins if item.plugin_id == "compact")
    assert compact.scope_config["keep_recent_turns"] == compact.effective_config["keep_recent_turns"] == 2
    assert catalog.revision == sha256(original).hexdigest()


def test_bundled_tree_lists_every_plugin_and_provider_setting():
    for entry in PluginTree.from_yaml(DEFAULT_TREE).entries:
        schema = loader.config_schema(entry)
        if schema is not None:
            assert entry.config.keys() == schema.model_fields.keys(), entry.id
            schema.model_validate(entry.config)
        if entry.id == "llm":
            for name, provider in entry.config["providers"].items():
                assert provider.keys() == ProviderConfig.model_fields.keys(), name
                ProviderConfig.model_validate(provider)
                for model in provider["models"]:
                    assert model.keys() == ModelConfig.model_fields.keys(), model["model"]
                    assert 0 < model["max_output_tokens"] < model["max_context_tokens"]


def test_catalog_keeps_environment_templates_when_displaying_configuration(tmp_path, monkeypatch):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    ensure_initial_config(paths)
    monkeypatch.setenv("XBOT_TEST_CONFIG_VALUE", "secret-placeholder")
    (paths.config_dir / "plugins.yaml").write_text(
        '- id: llm\n  config:\n    providers:\n      opencode-go:\n        api_key: "$${env:XBOT_TEST_CONFIG_VALUE}"\n',
        encoding="utf-8",
    )
    catalog = plugin_config_catalog(paths, tmp_path, "workspace")
    llm = next(item for item in catalog.plugins if item.plugin_id == "llm")
    assert llm.effective_config["providers"]["opencode-go"]["api_key"] == "$${env:XBOT_TEST_CONFIG_VALUE}"


def test_update_uses_scope_revision_and_validates_against_lower_layer(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ensure_initial_config(paths)

    global_catalog = plugin_config_catalog(paths, workspace, "global")
    updated_global = write_fixture_config(
        paths,
        workspace,
        "compact",
        PatchPluginConfig(
            scope="global",
            revision=global_catalog.revision,
            config={"automatic": False},
        ),
    )
    compact = next(item for item in updated_global.plugins if item.plugin_id == "compact")
    assert compact.scope_config == {"automatic": False}
    assert compact.effective_config == CompactConfig(automatic=False, summary_max_chars=12000).model_dump()

    workspace_catalog = plugin_config_catalog(paths, workspace, "workspace")
    updated_workspace = write_fixture_config(
        paths,
        workspace,
        "compact",
        PatchPluginConfig(
            scope="workspace",
            revision=workspace_catalog.revision,
            config={"keep_recent_turns": 2},
        ),
    )
    compact = next(item for item in updated_workspace.plugins if item.plugin_id == "compact")
    assert compact.scope_config == {"keep_recent_turns": 2}
    assert compact.effective_config == CompactConfig(
        automatic=False, keep_recent_turns=2, summary_max_chars=12000,
    ).model_dump()

    with pytest.raises(PluginConfigConflict):
        write_fixture_config(
            paths,
            workspace,
            "compact",
            PatchPluginConfig(
                scope="workspace",
                revision=workspace_catalog.revision,
                config={},
            ),
        )


def test_session_scope_uses_workspace_as_its_lower_layer(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ensure_initial_config(paths)
    (workspace / ".xbot").mkdir()
    (workspace / ".xbot" / "plugins.yaml").write_text(
        "- id: compact\n  config:\n    automatic: false\n",
        encoding="utf-8",
    )

    catalog = plugin_config_catalog(paths, workspace, "session", "session-1")
    # Session-scope writes are read live by settings readers, but mounted
    # plugins keep their config until the next mount, so the catalog reports
    # the conservative value instead of promising current-session behavior.
    assert catalog.applies_to == "new_sessions"
    compact = next(item for item in catalog.plugins if item.plugin_id == "compact")
    assert compact.effective_config["automatic"] is False

    updated = write_fixture_config(
        paths,
        workspace,
        "compact",
        PatchPluginConfig(
            scope="session",
            revision=catalog.revision,
            config={"keep_recent_turns": 2},
        ),
        session_id="session-1",
    )
    compact = next(item for item in updated.plugins if item.plugin_id == "compact")
    assert compact.scope_config == {"keep_recent_turns": 2}
    assert compact.effective_config == CompactConfig(
        automatic=False, keep_recent_turns=2, summary_max_chars=12000,
    ).model_dump()


def test_catalog_discovers_external_plugin_from_workspace_overlay(tmp_path, monkeypatch):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    plugin_root = workspace / ".xbot" / "plugins"
    plugin_root.mkdir(parents=True)
    (plugin_root / "external_demo").mkdir()
    (plugin_root / "external_demo" / "impl").mkdir()
    (plugin_root / "external_demo" / "impl" / "plugin.py").write_text(
        "from pydantic import BaseModel, ConfigDict\n"
        "class ExternalConfig(BaseModel):\n"
        "    model_config = ConfigDict(extra='forbid')\n"
        "    enabled: bool = True\n"
        "def mount_thread(ctx, config):\n"
        "    pass\n"
        "mount_thread.inject = ()\n"
        "mount_thread.provide = ()\n"
        "mount_thread.Config = ExternalConfig\n",
        encoding="utf-8",
    )
    (workspace / ".xbot" / "config.yaml").write_text(
        "{}\n",
        encoding="utf-8",
    )
    (workspace / ".xbot" / "plugins.yaml").write_text(
        "- id: external_demo\n  name: external_demo.impl.plugin\n  config: {}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(plugin_root))
    ensure_initial_config(paths)

    catalog = plugin_config_catalog(paths, workspace, "workspace")
    external = next(item for item in catalog.plugins if item.plugin_id == "external_demo")
    assert external.editable is True
    assert external.config_schema["type"] == "object"
    assert external.config_schema["properties"]["enabled"]["type"] == "boolean"
    assert external.config_schema["additionalProperties"] is False


def test_user_context_follows_session_overlay_writes(tmp_path):
    """The settings service reads the user identity live: a session-scope
    overlay write is visible without rebuilding the service, matching the
    freshness policy() already had."""
    from XBotv2.config.impl.service import ConfigService
    from xcore.api.context import Context

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ensure_initial_config(paths)

    service = ConfigService(
        paths,
        session_id="s",
        workspace_root=workspace,
        events=Context(),
    )
    # The resolved tree is the single source of the user context.
    assert service.user_context().user_name == "User"

    catalog = plugin_config_catalog(paths, workspace, "session", "s")
    write_fixture_config(
        paths,
        workspace,
        "config",
        PatchPluginConfig(
            scope="session",
            revision=catalog.revision,
            config={"user": {"user_name": "live-user", "user_id": "live-id"}},
        ),
        session_id="s",
    )

    # Same service instance: the reader re-resolves the overlay.
    refreshed = service.user_context()
    assert refreshed.user_name == "live-user"
    assert refreshed.user_id == "live-id"


async def test_settings_catalog_reads_each_layer_once(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from XBotv2.config.impl import plugin_catalog as catalog_module
    from XBotv2.config.impl.resources import ConfigResources

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    workspace = tmp_path / "workspace"
    info = SimpleNamespace(workspace_root=workspace, session_id="example")
    seen = []
    read_overlay = catalog_module.read_overlay_file

    def count_read(path, scope):
        seen.append(scope)
        return read_overlay(path, scope)

    monkeypatch.setattr(catalog_module, "read_overlay_file", count_read)
    resources = await ConfigResources(paths, loader).catalog(SimpleNamespace(thread_info=info))
    compact = next(resource for resource in resources if resource.id == "config:plugin.compact")
    assert compact.scopes == ("global", "workspace", "session")
    assert seen == list(compact.scopes)
