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
from XBotv2.llm.api.discovery import DISPATCH


class ToolRegistry:
    def __init__(self, parent_allows=None) -> None:
        self._entries: dict[str, ToolRegistration] = {}
        self._by_name: dict[str, ToolRegistration] = {}
        self._selection: frozenset[str] | None = None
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
        if name == DISPATCH.name:
            raise ValueError("call_tool is reserved for provider tool dispatch")
        ns = namespace or "builtin"
        full_name = name if ns == "builtin" else f"{ns}:{name}"
        if full_name in self._entries:
            raise ValueError(f"Tool {full_name!r} is already registered")
        duplicate = self._by_name.get(name)
        if duplicate is not None:
            raise ValueError(
                f"Tool name {name!r} is already registered as {duplicate.registered_name!r}"
            )
        schema = ToolSchema(
            name=tool.name,
            description=tool.description,
            parameters=tool.parameters,
        )
        entry = ToolRegistration(
            tool=tool,
            registered_name=full_name,
            namespace=ns,
            model_visible=model_visible,
            timeout_seconds=timeout_seconds,
        )
        self._entries[full_name] = self._by_name[name] = entry
        self._schemas[full_name] = schema
        self._enabled_schemas = None
        return full_name

    def unregister(self, name: str) -> bool:
        entry = self._entries.pop(name, None)
        if entry is None:
            return False
        del self._by_name[entry.tool.name]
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
        return [entry.tool for entry in self.visible_entries()]

    def visible_entries(self) -> Iterator[ToolRegistration]:
        return (
            entry for entry in self._entries.values()
            if entry.model_visible and self._is_enabled(entry.registered_name)
        )

    def schemas(self) -> tuple[ToolSchema, ...]:
        if self._enabled_schemas is None or self._parent_allows is not None:
            schemas = tuple(
                self._schemas[entry.registered_name] for entry in self.visible_entries()
            )
            previous = self._enabled_schemas
            if previous is None or len(previous) != len(schemas) or any(
                old is not new for old, new in zip(previous, schemas)
            ):
                self._enabled_schemas = schemas
        return self._enabled_schemas

    def names(self) -> list[str]:
        return [name for name in self._entries if self._is_enabled(name)]

    def registered_names(self) -> list[str]:
        return list(self._entries)

    def registered_entries(self) -> tuple[ToolRegistration, ...]:
        """Return all registered tools in registration order."""
        return tuple(self._entries.values())

    def restrict(self, selection: ToolSelection) -> list[str]:
        return self._select(None if isinstance(selection, AllTools) else self._expand(selection))

    def exclude(self, tool_names: list[str]) -> list[str]:
        """Hide tools matching selectors from the currently enabled set."""
        return self._select(self._local_selection() - self._expand(tool_names))

    def narrow(self, selectors: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(self._select(self._local_selection() & self._expand(selectors)))

    def _select(self, names: frozenset[str] | None) -> list[str]:
        if names != self._selection:
            self._selection = names
            self._enabled_schemas = None
        return self.names()

    def _local_selection(self) -> frozenset[str]:
        names = frozenset(self._entries)
        return names if self._selection is None else names & self._selection

    def _expand(self, selectors) -> frozenset[str]:
        return frozenset(name for selector in selectors for name in self._expand_selector(selector))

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
        selected = self._selection is None or name in self._selection
        return selected and (self._parent_allows is None or self._parent_allows(name))

    def _matches(self, name: str) -> Iterator[ToolRegistration]:
        exact = self._entries.get(name)
        if exact is not None:
            yield exact
        bare = self._by_name.get(name)
        if bare is not None and bare is not exact:
            yield bare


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
