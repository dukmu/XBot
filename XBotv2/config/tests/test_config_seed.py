from pathlib import Path
from dataclasses import replace
import pytest
import yaml
from XBotv2.config.api.contracts import PluginConfigConflict
from XBotv2.config.impl.plugin_catalog import read_overlay_document, write_overlay_document
from XBotv2.config.impl.seed import ensure_initial_config
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginOverlay, load_plugin_yaml


def test_initial_config_only_creates_config(tmp_path: Path) -> None:
    paths = RuntimePaths.from_data_dir(tmp_path / "data")

    ensure_initial_config(paths)

    assert (paths.config_dir / "plugins.yaml").is_file()
    assert not (paths.data_dir / ".agents").exists()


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
    raw = "# Source comment\nplugins: []\n"
    saved = write_overlay_document(paths, tmp_path, replace(document, text=raw), None)

    assert saved.text == raw
    assert saved.revision != document.revision
    with pytest.raises(PluginConfigConflict):
        write_overlay_document(paths, tmp_path, document, None)
    assert read_overlay_document(paths, tmp_path, "global", None).text == raw


def test_structured_overlay_uses_two_space_block_yaml_and_preserves_values(tmp_path: Path) -> None:
    from XBotv2.config.api.overlay import edit_plugin_overrides

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    current = read_overlay_document(paths, tmp_path, "global", None)
    raw = ("# Global configuration\nplugins:\n"
           "  - id: llm\n    config: {default_provider: mock}\n"
           "  - id: caption\n    config: {max_chars: 60}\n")
    source = write_overlay_document(paths, tmp_path, replace(current, text=raw), None)
    overrides = {
        "default_provider": "local",
        "providers": {"local": {"headers": {"X-Session": "$${session_id}"},
                                "models": [{"model": "one", "max_output_tokens": 4096}]}},
    }
    edited = edit_plugin_overrides(source, "llm", overrides)
    saved = write_overlay_document(paths, tmp_path, edited, None)
    assert saved.text.startswith("# Global configuration\nplugins:\n")
    assert "  - id: llm\n    config:\n      default_provider: local\n" in saved.text
    assert "      providers:\n        local:\n" in saved.text
    assert "          models:\n            - model: one\n              max_output_tokens: 4096\n" in saved.text
    assert "  - id: caption\n    config:\n      max_chars: 60\n" in saved.text
    assert load_plugin_yaml(saved.text)["plugins"] == [
        {"id": "llm", "config": overrides}, {"id": "caption", "config": {"max_chars": 60}},
    ]
