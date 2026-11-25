"""Present a compact model tool set while keeping all authorization in the registry."""

from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.provider import ToolSchema

DISCOVERY_TOOL = "discover_tools"


def _group(entry: ToolRegistration) -> str | None:
    if entry.tool.disclosure_group:
        return entry.tool.disclosure_group
    namespace = entry.namespace.partition(":")[0]
    return namespace if namespace in {"mcp", "skills"} else None


class ToolPresentation:
    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self._revealed: set[str] = set()

    def _groups(self) -> dict[str, list[ToolRegistration]]:
        groups: dict[str, list[ToolRegistration]] = {}
        for entry in self._registry.registered_entries():
            if (group := _group(entry)) is not None and self._registry.get(entry.registered_name):
                groups.setdefault(group, []).append(entry)
        return groups

    def schemas(self) -> tuple[ToolSchema, ...]:
        schemas = self._registry.schemas()
        if self._registry.get(DISCOVERY_TOOL) is None:
            return schemas
        groups = self._groups()
        if not groups:
            return tuple(schema for schema in schemas if schema.name != DISCOVERY_TOOL)
        hidden = {
            entry.tool.name for entries in groups.values() for entry in entries
            if entry.registered_name not in self._revealed
        }
        return tuple(schema for schema in schemas if schema.name not in hidden)

    def discover_tools(self, group: str = "", query: str = "") -> str:
        """Load schemas for a tool family when that capability is needed.

        Use browser for interactive pages, subagents for delegated work, skills
        for configured procedures, or mcp for external tool servers. Omit group
        to see the families available in this thread. A focused name or purpose
        query selects tools within a large family. Loaded schemas appear in the
        next model request and remain visible while this thread runtime is open.
        """
        groups = self._groups()
        group = group.strip().casefold()
        group = {"subagent": "subagents", "skill": "skills"}.get(group, group)
        if not group:
            available = ", ".join(f"{name} ({len(tools)})" for name, tools in sorted(groups.items()))
            return f"Available tool families: {available}" if available else "No additional tool families are configured."
        words = query.casefold().split()
        matches = []
        for entry in groups.get(group, ()):
            searchable = f"{entry.registered_name} {entry.tool.description}".casefold()
            if all(word in searchable for word in words):
                matches.append(entry)
        if not matches:
            return f"No enabled tools matched the {group!r} family and query."
        if len(matches) > 12:
            return f"{len(matches)} enabled tools match. Specify a narrower tool name or purpose."
        self._revealed.update(entry.registered_name for entry in matches)
        names = ", ".join(entry.tool.name for entry in matches)
        return f"Schemas available on the next model step: {names}"
