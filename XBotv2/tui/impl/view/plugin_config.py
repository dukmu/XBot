"""Project JSON Schema into settings controls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from pydantic import JsonValue

FieldKind = Literal["boolean", "integer", "number", "string", "enum", "object", "array", "json"]
FieldKey = str | int


@dataclass(frozen=True, slots=True)
class SchemaField:
    name: FieldKey
    label: str
    kind: FieldKind
    schema: dict[str, JsonValue]
    nullable: bool = False
    options: tuple[JsonValue, ...] = ()


def _resolve(source: dict, root: dict) -> tuple[dict, bool]:
    field = source
    nullable = False
    visited = set()
    while True:
        alternatives = field.get("anyOf")
        if isinstance(alternatives, list):
            non_null = [item for item in alternatives if isinstance(item, dict) and item.get("type") != "null"]
            if len(non_null) == 1 and all(isinstance(item, dict) for item in alternatives):
                nullable |= len(alternatives) > 1
                field = {key: value for key, value in field.items() if key != "anyOf"} | non_null[0]
                continue
        reference = field.get("$ref")
        if not isinstance(reference, str) or not reference.startswith("#/") or reference in visited:
            return field, nullable
        target = root
        for part in reference[2:].split("/"):
            target = target.get(part.replace("~1", "/").replace("~0", "~")) if isinstance(target, dict) else None
        if not isinstance(target, dict):
            return field, nullable
        visited.add(reference)
        field = target | {key: value for key, value in field.items() if key != "$ref"}


def schema_field(name: FieldKey, source: dict, root: dict, *, label: str | None = None) -> SchemaField:
    field, nullable = _resolve(source, root)
    enum = field.get("enum")
    options: tuple[JsonValue, ...] = ()
    kind: FieldKind = "json"
    if isinstance(enum, list) and enum and all(value is None or isinstance(value, (str, int, float, bool)) for value in enum):
        kind = "enum"
        options = tuple(enum)
        if nullable and None not in options:
            options += (None,)
    elif not any(key in field for key in ("$ref", "oneOf", "allOf", "not", "anyOf")):
        field_type = field.get("type")
        if field_type in ("boolean", "integer", "number", "string", "object", "array"):
            kind = field_type
    label = label or field.get("title") or str(name).replace("_", " ").capitalize()
    return SchemaField(name, str(label), kind, field, nullable, options)


def schema_fields(schema: dict | None, content=None, *, root: dict | None = None) -> tuple[SchemaField, ...]:
    if not schema:
        return ()
    root = schema if root is None else root
    if isinstance(content, list):
        item = collection_item(schema)
        if item is None:
            return ()
        return tuple(schema_field(index, item, root, label=f"Item {index + 1}") for index in range(len(content)))
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    fields = [
        schema_field(name, source, root)
        for name, source in properties.items() if isinstance(source, dict)
    ]
    if isinstance(content, dict):
        additional = collection_item(schema)
        fields.extend(schema_field(name, additional or {}, root, label=name) for name in content if name not in properties)
    return tuple(fields)


def collection_item(schema: dict) -> dict | None:
    key = "items" if schema.get("type") == "array" else "additionalProperties"
    item = schema.get(key)
    if isinstance(item, dict):
        return item
    return {} if item is True else None
