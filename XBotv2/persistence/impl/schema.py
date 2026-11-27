"""SQL storage layout and compilation of owner model declarations."""

from dataclasses import asdict
import json
import re

from XBotv2.persistence.api.contracts import Field, Model, OwnerSchema, ValueType


APPLICATION_ID = 0x58424442
FORMAT_VERSION = 2

CATALOG = """
CREATE TABLE storage_domains (
    owner TEXT PRIMARY KEY NOT NULL,
    version INTEGER NOT NULL,
    models TEXT NOT NULL
) STRICT;
CREATE TABLE storage_scopes (
    id INTEGER PRIMARY KEY,
    session TEXT NOT NULL,
    thread TEXT NOT NULL,
    parent INTEGER REFERENCES storage_scopes(id) ON DELETE CASCADE,
    UNIQUE(session, thread)
) STRICT;
CREATE INDEX storage_scope_children ON storage_scopes(parent);
INSERT INTO storage_scopes VALUES(1, '', '', NULL);
CREATE TABLE storage_removed_scopes (
    session TEXT NOT NULL,
    thread TEXT NOT NULL,
    PRIMARY KEY(session, thread)
) STRICT;
CREATE TABLE storage_scope_owners (
    scope INTEGER NOT NULL REFERENCES storage_scopes(id) ON DELETE CASCADE,
    owner TEXT NOT NULL REFERENCES storage_domains(owner),
    rows INTEGER NOT NULL,
    PRIMARY KEY(scope, owner)
) STRICT;
"""

_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_TYPES = {
    ValueType.BOOL: "INTEGER",
    ValueType.INT: "INTEGER",
    ValueType.FLOAT: "REAL",
    ValueType.TEXT: "TEXT",
    ValueType.BYTES: "BLOB",
}


def name(value: str) -> str:
    if _NAME.fullmatch(value) is None:
        raise ValueError(f"Invalid storage name: {value!r}")
    return value


def quoted(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def columns(names) -> str:
    return ", ".join(map(quoted, names))


def model_table(owner: str, model: str) -> str:
    return f"data:{owner}:{model}"


def _fields(fields: tuple[Field, ...]) -> dict[str, Field]:
    result = {name(field.name): field for field in fields}
    if len(result) != len(fields) or not result:
        raise ValueError("Storage fields must have distinct names")
    if any(not isinstance(field.type, ValueType) for field in fields):
        raise ValueError("Unknown storage field type")
    return result


def _validate_columns(keys, fields, *, required=True) -> None:
    if (required and not keys) or len(set(keys)) != len(keys) or not set(keys) <= fields.keys():
        raise ValueError("Invalid storage columns")


def validate(schema: OwnerSchema) -> None:
    name(schema.owner)
    if type(schema.version) is not int or schema.version < 1:
        raise ValueError("Storage schema version must be a positive integer")
    models = {name(model.name): model for model in schema.models}
    if not models or len(models) != len(schema.models):
        raise ValueError("An owner must declare distinct storage models")
    for model in schema.models:
        if model.level not in {"global", "session", "thread"}:
            raise ValueError("Unknown storage level")
        fields = _fields(model.fields)
        _validate_columns(model.primary_key, fields)
        if any(fields[key].nullable for key in model.primary_key):
            raise ValueError("Storage keys cannot be nullable")
        for index in model.indexes:
            _validate_columns(index.columns, fields)
        for reference in model.references:
            _validate_columns(reference.columns, fields)
            target = models.get(reference.model)
            if (
                target is None
                or target.level != model.level
                or len(reference.columns) != len(target.primary_key)
                or reference.on_delete not in {"restrict", "cascade"}
            ):
                raise ValueError("Invalid storage reference")
    if len({name(query.name) for query in schema.queries}) != len(schema.queries):
        raise ValueError("Storage queries must have distinct names")
    for query in schema.queries:
        fields = _fields(query.fields)
        _validate_columns(query.order, fields, required=False)
        if query.level not in {"global", "session", "thread"} or (
            query.all_scopes and query.level != "global"
        ):
            raise ValueError("Invalid storage query scope")
        if any(fields[key].nullable for key in query.order):
            raise ValueError("Storage sort keys cannot be nullable")
    if len({name(mutation.name) for mutation in schema.mutations}) != len(schema.mutations):
        raise ValueError("Storage mutations must have distinct names")
    for mutation in schema.mutations:
        fields = _fields(models[mutation.model].fields)
        _validate_columns(mutation.where, fields)
        _validate_columns(mutation.set_fields, fields, required=False)
        if set(mutation.set_fields) & set(models[mutation.model].primary_key):
            raise ValueError("Storage mutations cannot change record identity")


def definition(schema: OwnerSchema) -> str:
    return json.dumps(
        [asdict(model) for model in sorted(schema.models, key=lambda model: model.name)],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def create_model(owner: str, model: Model, models: dict[str, Model]):
    table = quoted(model_table(owner, model.name))
    fields = ["_scope INTEGER NOT NULL REFERENCES storage_scopes(id) ON DELETE CASCADE"]
    for field in model.fields:
        output = f"{quoted(field.name)} {_TYPES[field.type]}"
        if not field.nullable:
            output += " NOT NULL"
        if field.type is ValueType.BOOL:
            output += f" CHECK ({quoted(field.name)} IN (0, 1))"
        fields.append(output)
    fields.append(f"PRIMARY KEY ({columns(('_scope', *model.primary_key))})")
    for reference in model.references:
        target = models[reference.model]
        fields.append(
            f"FOREIGN KEY ({columns(('_scope', *reference.columns))}) "
            f"REFERENCES {quoted(model_table(owner, target.name))}"
            f"({columns(('_scope', *target.primary_key))}) ON DELETE {reference.on_delete.upper()}"
        )
    yield f"CREATE TABLE {table} ({', '.join(fields)}) STRICT, WITHOUT ROWID"
    for number, index in enumerate(model.indexes):
        unique = "UNIQUE " if index.unique else ""
        keys = index.columns if index.across_scopes else ("_scope", *index.columns)
        yield f"CREATE {unique}INDEX {quoted(f'index:{owner}:{model.name}:{number}')} ON {table} ({columns(keys)})"

    # Exact owner participation can be queried without opening owner records.
    prefix = f"count:{owner}:{model.name}"
    yield (
        f"CREATE TRIGGER {quoted(prefix + ':insert')} AFTER INSERT ON {table} BEGIN "
        "INSERT INTO storage_scope_owners VALUES (NEW._scope, "
        f"'{owner}', 1) ON CONFLICT (scope, owner) DO UPDATE SET rows = rows + 1; END"
    )
    yield (
        f"CREATE TRIGGER {quoted(prefix + ':delete')} AFTER DELETE ON {table} BEGIN "
        f"UPDATE storage_scope_owners SET rows = rows - 1 WHERE scope = OLD._scope AND owner = '{owner}'; "
        f"DELETE FROM storage_scope_owners WHERE scope = OLD._scope AND owner = '{owner}' AND rows = 0; END"
    )
