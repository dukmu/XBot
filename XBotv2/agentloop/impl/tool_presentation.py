"""Present a compact model tool set while keeping all authorization in the registry."""

import re

from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.provider import ToolSchema

DISCOVERY_TOOL = "discover_tools"
_MAX_LOADED = 3
_QUERY_WORD = re.compile(r"[^\W_]+")
_COMMON_WORDS = frozenset({"a", "an", "and", "for", "how", "i", "the", "to", "use", "with"})


def _group(entry: ToolRegistration) -> str | None:
    if entry.tool.disclosure_group:
        return entry.tool.disclosure_group
    namespace = entry.namespace.partition(":")[0]
    return namespace if namespace in {"mcp", "skills"} else None


def _words(text: str) -> tuple[str, ...]:
    return tuple(_QUERY_WORD.findall(text.casefold()))


def _match(entry: ToolRegistration, query: str, terms: set[str]) -> tuple[bool, int, int]:
    names = set(_words(entry.registered_name))
    descriptions = set(_words(entry.tool.description))
    exact = query in (entry.tool.name.casefold(), entry.registered_name.casefold())
    return exact, len(terms & (names | descriptions)), len(terms & names)


class ToolPresentation:
    def __init__(self, registry: ToolRegistry) -> None:
        self._registry = registry
        self._revealed: dict[str, ToolRegistration] = {}

    def _groups(self) -> dict[str, list[ToolRegistration]]:
        groups: dict[str, list[ToolRegistration]] = {}
        for entry in self._registry.registered_entries():
            if (group := _group(entry)) is not None and self._registry.get(entry.registered_name):
                groups.setdefault(group, []).append(entry)
        return groups

    def schemas(self) -> tuple[ToolSchema, ...]:
        schemas = self._registry.schemas()
        if self._registry.get(DISCOVERY_TOOL) is None:
            self._revealed.clear()
            return schemas
        groups = self._groups()
        optional = {
            entry.registered_name: entry for entries in groups.values() for entry in entries
        }
        self._revealed = {
            name: entry for name, entry in self._revealed.items() if optional.get(name) is entry
        }
        if not groups:
            return tuple(schema for schema in schemas if schema.name != DISCOVERY_TOOL)
        names = {entry.tool.name for entry in optional.values()}
        available = {schema.name: schema for schema in schemas}
        return (
            *(schema for schema in schemas if schema.name not in names),
            *(available[entry.tool.name] for entry in self._revealed.values()),
        )

    def discover_tools(self, group: str = "", query: str = "") -> str:
        """Find optional tools by a name or brief task, then load matching schemas.

        Use planning for task tracking, access for permission or sandbox
        requests, and session for older history, titles or compaction. Use web
        for search or page text, browser for interactive pages, subagents for
        delegated work, skills for procedures, or mcp for external tool servers.
        Leave both blank to list families. A query searches all families unless
        a group is given.
        Give up to three exact tool names in query, separated by spaces or
        commas, to load them together. Loaded schemas are visible on the next
        step.
        """
        groups = self._groups()
        group = group.strip().casefold()
        group = {"subagent": "subagents", "skill": "skills"}.get(group, group)
        query = query.strip().casefold()
        phrase = _words(query)
        if not group and not phrase:
            available = ", ".join(f"{name} ({len(tools)})" for name, tools in sorted(groups.items()))
            if available:
                return f"Available tool families: {available}"
            return "No additional tool families are available in this thread."
        candidates = (
            groups.get(group, [])
            if group
            else [entry for entries in groups.values() for entry in entries]
        )
        requested = tuple(dict.fromkeys(query.replace(",", " ").split()))
        exact_entries = (
            {
                name.casefold(): entry
                for entry in candidates
                for name in (entry.tool.name, entry.registered_name)
            }
            if len(requested) > 1
            else {}
        )
        if exact_entries and all(name in exact_entries for name in requested):
            matches = list(
                {
                    exact_entries[name].registered_name: exact_entries[name] for name in requested
                }.values()
            )
            if len(matches) > _MAX_LOADED:
                return "Choose at most three exact tool names per query."
        elif phrase:
            terms = set(phrase) - _COMMON_WORDS or set(phrase)
            ranked = sorted(
                ((_match(entry, query, terms), entry) for entry in candidates),
                key=lambda item: item[0],
                reverse=True,
            )
            if not ranked or not ranked[0][0][1]:
                matches = []
            elif ranked[0][0][0]:
                matches = [ranked[0][1]]
            else:
                best_hits = ranked[0][0][1]
                matches = [entry for (_, hits, _), entry in ranked if hits == best_hits][
                    :_MAX_LOADED
                ]
        else:
            matches = candidates
        if not matches:
            scope = f"the {group!r} family and query" if group else "the query"
            return f"No enabled tools matched {scope}."
        if not phrase and len(matches) > _MAX_LOADED:
            if len(matches) > 12:
                return (
                    f"{len(matches)} enabled tools match. Specify a narrower tool name or purpose."
                )
            names = ", ".join(entry.tool.name for entry in matches)
            return f"Choose up to three {group} tools by exact name in one query: {names}"
        for entry in matches:
            if self._revealed.get(entry.registered_name) is not entry:
                self._revealed.pop(entry.registered_name, None)
                self._revealed[entry.registered_name] = entry
        names = ", ".join(entry.tool.name for entry in matches)
        return f"Schemas available on the next model step: {names}"
