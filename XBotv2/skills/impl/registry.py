"""Discover Agent Skills metadata and load the Markdown on demand."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from pydantic import JsonValue

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_TOOL = re.compile(r"[a-zA-Z0-9_*?.-]+(?:\([^()\r\n]+\))?")
_DISCOVERY_PATHS = (".claude/skills", ".agents/skills", ".opencode/skills")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    scope: str
    content: str = ""
    allowed_tools: tuple[str, ...] = ()
    license: str | None = None
    compatibility: str | None = None
    metadata: dict[str, str] = field(default_factory=dict)
    disable_model_invocation: bool = False
    user_invocable: bool = True

    def to_model(self) -> dict[str, JsonValue]:
        return {
            "name": self.name,
            "description": self.description,
            "path": str(self.path),
            "content": self.content,
            "allowed_tools": list(self.allowed_tools),
            "license": self.license,
            "compatibility": self.compatibility,
            "metadata": self.metadata,
        }


class SkillRegistry:
    def __init__(self) -> None:
        self._skills: dict[str, Skill] = {}

    def discover(self, workspace: Path, *, global_dirs=()) -> None:
        self._skills.clear()
        current = workspace = workspace.resolve()
        git_root = next(
            (path for path in (current, *current.parents) if (path / ".git").exists()),
            current,
        )
        while True:
            for relative in _DISCOVERY_PATHS:
                self._scan_dir(current / relative, "project")
            if current == git_root:
                break
            current = current.parent
        seen = set()
        for directory in global_dirs:
            try:
                path = (workspace / Path(directory).expanduser()).resolve()
                if path not in seen:
                    seen.add(path)
                    self._scan_dir(path, "global")
            except (OSError, RuntimeError):
                continue

    def list_skills(self) -> list[Skill]:
        return sorted(self._skills.values(), key=lambda skill: skill.name)

    def find(self, name: str) -> Skill | None:
        return self._skills.get(name)

    def load_skill(self, name: str) -> Skill | None:
        skill = self.find(name)
        return _read(skill.path, skill.scope, body=True) if skill is not None else None

    def _scan_dir(self, directory: Path, scope: str) -> None:
        try:
            paths = list(directory.iterdir())
        except OSError:
            return
        for path in paths:
            if path.name not in self._skills and path.is_dir():
                if skill := _read(path / "SKILL.md", scope):
                    self._skills[skill.name] = skill


def _read(path: Path, scope: str, *, body: bool = False) -> Skill | None:
    try:
        with path.open(encoding="utf-8") as file:
            if file.readline().rstrip("\n") != "---":
                return None
            frontmatter = []
            for line in file:
                if line.rstrip("\n") == "---":
                    break
                frontmatter.append(line)
            else:
                return None
            fm = yaml.safe_load("".join(frontmatter))
            if not isinstance(fm, dict):
                return None
            name = fm.get("name")
            description = fm.get("description")
            license_name = fm.get("license")
            compatibility = fm.get("compatibility")
            metadata = fm.get("metadata", {})
            disable_model = fm.get("disable-model-invocation", False)
            user_invocable = fm.get("user-invocable", True)
            if not isinstance(name, str) or len(name) > 64 or not _NAME.fullmatch(name):
                return None
            if name != path.parent.name or not _bounded_text(description, 1024):
                return None
            if "license" in fm and not isinstance(license_name, str):
                return None
            if "compatibility" in fm and not _bounded_text(compatibility, 500):
                return None
            if not isinstance(metadata, dict) or not all(
                isinstance(key, str) and isinstance(value, str) for key, value in metadata.items()
            ):
                return None
            if not isinstance(disable_model, bool) or not isinstance(user_invocable, bool):
                return None
            return Skill(
                name=name,
                description=description.strip(),
                path=path,
                scope=scope,
                content=file.read() if body else "",
                allowed_tools=_tool_names(fm.get("allowed-tools", [])),
                license=license_name,
                compatibility=compatibility,
                metadata=metadata,
                disable_model_invocation=disable_model,
                user_invocable=user_invocable,
            )
    except (OSError, UnicodeError, yaml.YAMLError, ValueError):
        return None


def _bounded_text(value: object, limit: int) -> bool:
    return isinstance(value, str) and 1 <= len(value.strip()) <= limit


def _tool_names(value: object) -> tuple[str, ...]:
    if isinstance(value, list) and all(
        isinstance(item, str) and _TOOL.fullmatch(item.strip()) for item in value
    ):
        return tuple(item.strip() for item in value)
    if isinstance(value, str):
        names = []
        while value := value.lstrip(" \t\r\n,"):
            match = _TOOL.match(value)
            if not match:
                break
            names.append(match[0])
            value = value[match.end():]
            if value and value[0] not in " \t\r\n,":
                break
        else:
            return tuple(names)
    raise ValueError("Invalid skill tool list")
