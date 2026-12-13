"""Present a compact model tool set while keeping all authorization in the registry."""

import re
from heapq import nlargest

from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.provider import ToolSchema

DISCOVERY_TOOL = "discover_tools"
_MAX_LOADED = 3
_QUERY_WORD = re.compile(r"[^\W_]+")
_COMMON_WORDS = frozenset({"a", "an", "and", "for", "how", "i", "the", "to", "use", "with"})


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
        self._available: tuple[ToolSchema, ...] | None = None
        self._groups: dict[str, list[ToolRegistration]] = {}
        self._schema_by_name: dict[str, ToolSchema] = {}
        self._base: tuple[ToolSchema, ...] = ()
        self._presented: tuple[ToolSchema, ...] | None = None

    def _refresh(self) -> None:
        schemas = self._registry.schemas()
        if schemas is self._available:
            return
        self._available = schemas
        self._schema_by_name = available = {schema.name: schema for schema in schemas}
        self._groups = groups = {}
        self._presented = None
        for entry in self._registry.registered_entries():
            if (group := entry.tool.disclosure_group) and entry.tool.name in available:
                groups.setdefault(group, []).append(entry)
        discovery = available.get(DISCOVERY_TOOL)
        if discovery is None:
            self._revealed.clear()
            self._base = schemas
            return
        optional = {
            entry.registered_name: entry for entries in groups.values() for entry in entries
        }
        self._revealed = {
            name: entry for name, entry in self._revealed.items() if optional.get(name) is entry
        }
        if not groups:
            self._base = tuple(schema for schema in schemas if schema is not discovery)
            return
        names = {entry.tool.name for entry in optional.values()}
        families = ", ".join(sorted(groups))
        discovery_with_families = discovery.model_copy(update={
            "description": f"{discovery.description}\n\nAvailable families: {families}.",
        })
        self._base = tuple(
            discovery_with_families if schema is discovery else schema
            for schema in schemas if schema.name not in names
        )

    def schemas(self) -> tuple[ToolSchema, ...]:
        self._refresh()
        if self._presented is None:
            self._presented = self._base + tuple(
                self._schema_by_name[entry.tool.name] for entry in self._revealed.values()
            )
        return self._presented

    def discover_tools(self, group: str = "", query: str = "") -> str:
        """Find optional tools by a name or brief task, then load matching schemas.

        Leave both blank to list families. A query searches all families unless
        a group is given.
        Give up to three exact tool names in query, separated by spaces or
        commas, to load them together. Loaded schemas are visible on the next
        step.
        """
        self._refresh()
        groups = self._groups
        group = group.strip().casefold()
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
            ranked = nlargest(
                _MAX_LOADED,
                ((_match(entry, query, terms), entry) for entry in candidates),
                key=lambda item: item[0],
            )
            if not ranked or not ranked[0][0][1]:
                matches = []
            elif ranked[0][0][0]:
                matches = [ranked[0][1]]
            else:
                best_hits = ranked[0][0][1]
                matches = [entry for (_, hits, _), entry in ranked if hits == best_hits]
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
            if DISCOVERY_TOOL in self._schema_by_name and self._revealed.get(entry.registered_name) is not entry:
                self._revealed.pop(entry.registered_name, None)
                self._revealed[entry.registered_name] = entry
                self._presented = None
        names = ", ".join(entry.tool.name for entry in matches)
        return f"Schemas available on the next model step: {names}"
