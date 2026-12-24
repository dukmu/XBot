"""Present a compact model tool set while keeping all authorization in the registry."""

import json
import re
from heapq import nlargest

from XBotv2.agentloop.api.contracts import ToolRegistration
from XBotv2.agentloop.impl.tool_registry import ToolRegistry
from XBotv2.core.api.provider import ToolSchema
from XBotv2.core.api.tools import DISCOVERY_TOOL

_AUTO_LOAD_LIMIT = 3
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
        self._available: tuple[ToolSchema, ...] | None = None
        self._groups: dict[str, list[ToolRegistration]] = {}
        self._schema_by_name: dict[str, ToolSchema] = {}
        self._presented: tuple[ToolSchema, ...] = ()
        self.deferred: tuple[ToolSchema, ...] = ()

    def _refresh(self) -> None:
        schemas = self._registry.schemas()
        if schemas is self._available:
            return
        self.deferred = ()
        self._available = schemas
        self._schema_by_name = available = {schema.name: schema for schema in schemas}
        self._groups = groups = {}
        for entry in self._registry.registered_entries():
            if (group := entry.tool.disclosure_group) and entry.tool.name in available:
                groups.setdefault(group, []).append(entry)
        discovery = available.get(DISCOVERY_TOOL)
        if discovery is None:
            self._presented = schemas
            return
        if not groups:
            self._presented = tuple(schema for schema in schemas if schema is not discovery)
            return
        optional = {entry.tool.name for entries in groups.values() for entry in entries}
        families = ", ".join(sorted(groups))
        available[DISCOVERY_TOOL] = discovery.model_copy(update={
            "description": f"{discovery.description}\n\nAvailable families: {families}.",
        })
        self._presented = tuple(schema for name, schema in available.items() if name not in optional)
        self.deferred = tuple(schema for name, schema in available.items() if name in optional)

    def schemas(self) -> tuple[ToolSchema, ...]:
        self._refresh()
        return self._presented

    def discover_tools(self, group: str = "", query: str = "") -> str:
        """Find optional tools by a name or brief task, return matching schemas.

        Leave both blank to list families. A query searches all families unless
        a group is given.
        Give exact tool names in query, separated by spaces or
        commas, to load them together. Use the returned parameter schemas on the next step.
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
        elif phrase:
            terms = set(phrase) - _COMMON_WORDS or set(phrase)
            ranked = nlargest(
                _AUTO_LOAD_LIMIT,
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
        if not phrase and len(matches) > _AUTO_LOAD_LIMIT:
            names = ", ".join(entry.tool.name for entry in matches)
            return f"Choose {group} tools by exact name: {names}"
        return json.dumps({
            "tools": [self._schema_by_name[entry.tool.name].model_dump(mode="json") for entry in matches],
        }, ensure_ascii=False, separators=(",", ":"))
