"""Agent-loop tool registry with namespace-aware registration and filtering.

Namespaced tools use the format ``namespace:name``. Built-in tools are
bare names (default namespace).

``restrict()`` supports namespace patterns:
  - ``AllTools``: every registered model-visible tool
  - ``"shell"``: bare name match
  - ``"filesystem*"``: all tools with that prefix
  - ``"skills:*"``: all discovered skill tools
  - ``"skills:global:*"``: all global skill tools
  - ``"mcp:github:*"``: all tools from one MCP server
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from XBotv2.agentloop.api.contracts import AllTools, ToolRegistration, ToolSelection
from XBotv2.core.api.tools import Tool
from XBotv2.core.api.provider import ToolSchema


class ToolRegistry:
    def __init__(self, parent_allows=None) -> None:
        self._entries: dict[str, ToolRegistration] = {}
        self._selection: ToolSelection = AllTools()
        self._schemas: dict[str, ToolSchema] = {}
        self._enabled_schemas: tuple[ToolSchema, ...] | None = None
        self._parent_allows = parent_allows

    def register(
        self,
        tool: Tool,
        *,
        namespace: str | None = None,
        model_visible: bool = True,
        timeout_seconds: float | None = None,
    ) -> str:
        name = tool.name
        ns = namespace or "builtin"
        full_name = name if ns == "builtin" else f"{ns}:{name}"
        if full_name in self._entries:
            raise ValueError(f"Tool {full_name!r} is already registered")
        duplicate = next(
            (
                entry.registered_name
                for entry in self._entries.values()
                if entry.tool.name == name
            ),
            None,
        )
        if duplicate is not None:
            raise ValueError(
                f"Tool name {name!r} is already registered as {duplicate!r}"
            )
        schema = ToolSchema(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
        )
        self._entries[full_name] = ToolRegistration(
            tool=tool,
            registered_name=full_name,
            namespace=ns,
            model_visible=model_visible,
            timeout_seconds=timeout_seconds,
        )
        self._schemas[full_name] = schema
        self._enabled_schemas = None
        return full_name

    def unregister(self, name: str) -> bool:
        if name not in self._entries:
            return False
        del self._entries[name]
        del self._schemas[name]
        self._enabled_schemas = None
        # Selection belongs to the Agent and survives a tool owner's remount.
        return True

    def get(self, name: str) -> ToolRegistration | None:
        return next(
            (
                entry
                for entry in self._matches(name)
                if entry.model_visible and self._is_enabled(entry.registered_name)
            ),
            None,
        )

    def get_registered(self, name: str) -> ToolRegistration | None:
        """Resolve an entry without applying model-visible tool restrictions."""
        return next(self._matches(name), None)

    def registered(self, name: str) -> bool:
        return name in self._entries and self._is_enabled(name)

    def get_all(self) -> list[Tool]:
        return [
            entry.tool
            for name, entry in self._entries.items()
            if entry.model_visible and self._is_enabled(name)
        ]

    def schemas(self) -> tuple[ToolSchema, ...]:
        if self._enabled_schemas is None or self._parent_allows is not None:
            self._enabled_schemas = tuple(
                self._schemas[name]
                for name, entry in self._entries.items()
                if entry.model_visible and self._is_enabled(name)
            )
        return self._enabled_schemas

    def names(self) -> list[str]:
        return [name for name in self._entries if self._is_enabled(name)]

    def registered_names(self) -> list[str]:
        return list(self._entries)

    def registered_entries(self) -> tuple[ToolRegistration, ...]:
        """Return all registered tools in registration order."""
        return tuple(self._entries.values())

    def restrict(self, selection: ToolSelection) -> list[str]:
        if isinstance(selection, AllTools):
            if not isinstance(self._selection, AllTools):
                self._enabled_schemas = None
            self._selection = selection
            return self.names()

        expanded: set[str] = set()
        for selector in selection:
            matches = self._expand_selector(selector)
            expanded.update(matches)
        selected = tuple(sorted(expanded))
        if selected != self._selection:
            self._enabled_schemas = None
        self._selection = selected
        return self.names()

    def exclude(self, tool_names: list[str]) -> list[str]:
        """Hide tools matching selectors from the currently enabled set."""
        disabled = {
            name
            for selector in tool_names
            for name in self._expand_selector(selector)
        }
        selected = tuple(
            name for name in self._entries
            if name not in disabled and (isinstance(self._selection, AllTools) or name in self._selection)
        )
        if selected != self._selection:
            self._enabled_schemas = None
        self._selection = selected
        return self.names()

    def narrow(self, selectors: tuple[str, ...]) -> tuple[str, ...]:
        allowed = {name for selector in selectors for name in self._expand_selector(selector)}
        self._selection = tuple(
            name for name in self._entries
            if name in allowed and (isinstance(self._selection, AllTools) or name in self._selection)
        )
        self._enabled_schemas = None
        return tuple(self.names())

    def __len__(self) -> int:
        return len(self.names())

    def __contains__(self, name: str) -> bool:
        return self.registered(name)

    def _expand_selector(self, selector: str) -> list[str]:
        if selector in self._entries:
            return [selector]

        if ":" in selector:
            ns, _, name_part = selector.partition(":")
            ns_re = _wildcard_to_regex(ns)
            name_re = _wildcard_to_regex(name_part)
            pattern = re.compile(f"^{ns_re}:{name_re}$")
            return sorted(n for n in self._entries if pattern.match(n))

        if selector.endswith("*"):
            prefix = selector.rstrip("*")
            return sorted(n for n in self._entries if n.startswith(prefix))

        prefix_matches = [n for n in self._entries if n == selector or (":" not in n and n.startswith(selector))]
        if prefix_matches:
            return sorted(prefix_matches)
        return sorted(n for n in self._entries if n.endswith(f":{selector}"))

    def _is_enabled(self, name: str) -> bool:
        selected = isinstance(self._selection, AllTools) or name in self._selection
        return selected and (self._parent_allows is None or self._parent_allows(name))

    def _matches(self, name: str) -> Iterator[ToolRegistration]:
        exact = self._entries.get(name)
        if exact is not None:
            yield exact
        yield from (
            entry
            for entry in self._entries.values()
            if entry is not exact and entry.tool.name == name
        )


def _wildcard_to_regex(pattern: str) -> str:
    result = []
    for ch in pattern:
        if ch == "*":
            result.append(".*")
        elif ch == "?":
            result.append(".")
        elif ch in r".^$+?{}[]|()\\":
            result.append("\\" + ch)
        else:
            result.append(ch)
    return "".join(result)
