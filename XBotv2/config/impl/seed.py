"""Materialize the editable global configuration overlay."""

from __future__ import annotations

_INITIAL_PLUGINS_YAML = """\
# Global plugin overrides. Workspace and session
# settings take precedence. Omitted fields inherit.
# Use /settings to edit provider entries:
# - id: llm
#   config:
#     default_provider: minimax
"""

def ensure_initial_config(paths) -> None:
    """Write the editable global defaults on first use."""
    paths.config_dir.mkdir(parents=True, exist_ok=True)
    plugins_file = paths.config_dir / "plugins.yaml"
    if not plugins_file.exists():
        plugins_file.write_text(_INITIAL_PLUGINS_YAML, encoding="utf-8")


__all__ = ["ensure_initial_config"]
