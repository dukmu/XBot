"""Peewee declarations for the backend's ownership and scope tables."""

from peewee import BlobField, CompositeKey, ForeignKeyField, IntegerField, Model, TextField

from XBotv2.persistence.api.orm import ScopeRecord


class DomainRecord(Model):
    owner = TextField(primary_key=True)
    schema_digest = BlobField()

    class Meta:
        database = ScopeRecord._meta.database
        table_name = "storage_domains"
        without_rowid = True
        strict_tables = True


class RemovedScope(Model):
    session = TextField()
    thread = TextField()

    class Meta:
        database = ScopeRecord._meta.database
        table_name = "storage_removed_scopes"
        without_rowid = True
        strict_tables = True
        primary_key = CompositeKey("session", "thread")


class ScopeOwner(Model):
    scope = ForeignKeyField(ScopeRecord, column_name="scope", on_delete="CASCADE", lazy_load=False, index=False)
    owner = ForeignKeyField(DomainRecord, column_name="owner", lazy_load=False, index=False)
    rows = IntegerField()

    class Meta:
        database = ScopeRecord._meta.database
        table_name = "storage_scope_owners"
        without_rowid = True
        strict_tables = True
        primary_key = CompositeKey("scope", "owner")


def execute(connection, query):
    statement, params = query.sql()
    return connection.execute(statement, params)


def ddl(model):
    yield model._schema._create_table(safe=False).query()
    yield from (index.query() for index in model._schema._create_indexes(safe=False))


def initialize_catalog(connection):
    for model in (DomainRecord, ScopeRecord, RemovedScope, ScopeOwner):
        for statement, params in ddl(model):
            connection.execute(statement, params)
    execute(connection, ScopeRecord.insert(id=1, session="", thread="", parent=None))
