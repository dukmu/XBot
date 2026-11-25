from pathlib import Path
from dataclasses import replace
import pytest
import yaml
from XBotv2.config.api.contracts import PluginConfigConflict
from XBotv2.config.impl.plugin_catalog import read_overlay_document, write_overlay_document
from XBotv2.config.impl.seed import ensure_initial_config
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginOverlay, load_plugin_yaml
from XBotv2.loader.api.service import create_loader


def test_initial_config_materializes_packaged_plugin_skill(tmp_path: Path) -> None:
    paths = RuntimePaths.from_data_dir(tmp_path / "data")

    ensure_initial_config(paths)

    skill = paths.data_dir / ".agents" / "skills" / "xbot-plugin-development" / "SKILL.md"
    assert skill.is_file()
    assert "xbot-plugin-development" in skill.read_text(encoding="utf-8")
    references = skill.parent / "references"
    assert references.is_dir()


def test_initial_config_preserves_unrelated_global_skills(tmp_path: Path) -> None:
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    custom = paths.data_dir / ".agents" / "skills" / "my-skill" / "SKILL.md"
    custom.parent.mkdir(parents=True)
    custom.write_text("custom", encoding="utf-8")

    ensure_initial_config(paths)

    assert custom.read_text(encoding="utf-8") == "custom"


def test_initial_plugin_overlay_is_accepted_by_runtime_parser(tmp_path: Path) -> None:
    paths = RuntimePaths.from_data_dir(tmp_path / "data")

    ensure_initial_config(paths)

    assert PluginOverlay.from_yaml(paths.config_dir / "plugins.yaml").patches == []


def test_plugin_yaml_keeps_quoted_scalars_and_reports_duplicate_keys() -> None:
    assert load_plugin_yaml("tag: '001'\nmode: \"false\"\nmissing: '~'\n") == {
        "tag": "001", "mode": "false", "missing": "~",
    }
    with pytest.raises(yaml.YAMLError, match="duplicate key 'mode'"):
        load_plugin_yaml("scope:\n  mode: a\n  mode: b\n")


def test_overlay_saves_exact_yaml_and_rejects_a_stale_draft(tmp_path: Path) -> None:
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    document = read_overlay_document(paths, tmp_path, "global", None)
    loader = create_loader()
    raw = "# Source comment\nplugins: []\n"
    saved = write_overlay_document(
        paths, tmp_path, replace(document, text=raw), None, loader=loader
    )

    assert saved.text == raw
    assert saved.revision != document.revision
    with pytest.raises(PluginConfigConflict):
        write_overlay_document(paths, tmp_path, document, None, loader=loader)
    assert read_overlay_document(paths, tmp_path, "global", None).text == raw
