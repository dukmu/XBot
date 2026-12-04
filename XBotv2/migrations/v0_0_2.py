"""Move 0.0.1 databases and rollout histories to format 4."""

from hashlib import sha256
import json

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.api.log import MAX_BATCH_BYTES
from XBotv2.persistence.impl.catalog import DomainRecord, ScopeOwner, ddl
from XBotv2.persistence.impl.jsonl import Jsonl
from XBotv2.persistence.impl.orm import Domain, Transaction, owner_schema
from XBotv2.persistence.impl.schema import quoted


RELEASE = "0.0.2"
STORAGE_FROM, STORAGE_TO = 3, 4
# Format-3 source used to verify the first 0.0.2 candidate before a 0.0.1 tag exists.
PREVIOUS_SOURCE = "8536ecb2ac7e9df40a8dd3443d611b6a9328e7c4"
_ARTIFACTS = "data:agentloop:artifact_refs"
_CHECKPOINT = "data:agentloop:rollout_checkpoint"
_FOREIGN = "legacy_storage_domains_v3"


def _target_models():
    from XBotv2.agentloop.impl.storage import MODELS as agent
    from XBotv2.goal.impl.plugin import GoalRecord
    from XBotv2.jobs.impl.history import JobRecord
    from XBotv2.permissions.impl.storage import GrantRecord
    from XBotv2.session.impl.storage import CatalogRecord, SessionRecord, ThreadRecord
    from XBotv2.team.impl.storage import MODELS as team
    from XBotv2.todolist.impl.storage import MODELS as todo
    from XBotv2.usage.impl.storage import UsageRecord
    from XBotv2.workspaces.impl.storage import MODELS as workspaces

    return {
        "agentloop": agent,
        "goal": (GoalRecord,),
        "jobs": (JobRecord,),
        "permissions": (GrantRecord,),
        "session": (SessionRecord, ThreadRecord, CatalogRecord),
        "teams": team,
        "todolist": todo,
        "usage": (UsageRecord,),
        "workspaces": workspaces,
    }


def upgrade(connection, paths, _workspace, backups):
    target_models = _target_models()
    connection.execute("PRAGMA defer_foreign_keys = ON")
    domains = connection.execute("SELECT owner, version, models FROM storage_domains").fetchall()
    known = {owner for owner, _, _ in domains if owner in target_models}
    old_tables = {
        f"data:{owner}:{model['name']}"
        for owner, _, definition in domains
        if owner in known
        for model in json.loads(definition)
    }
    copies = {}
    for table in sorted(old_tables):
        if table.startswith("data:agentloop:") and table not in {_ARTIFACTS, _CHECKPOINT}:
            continue
        temporary = f"xbot_v3_{len(copies)}"
        connection.execute(f"CREATE TEMP TABLE {temporary} AS SELECT * FROM {quoted(table)}")
        copies[table] = temporary
    for table in old_tables:
        for (trigger,) in connection.execute(
            "SELECT name FROM sqlite_schema WHERE type = 'trigger' AND tbl_name = ?",
            (table,),
        ).fetchall():
            connection.execute(f"DROP TRIGGER {quoted(trigger)}")
    _drop_tables(connection, old_tables)

    foreign = [(owner, version, models) for owner, version, models in domains if owner not in known]
    if foreign:
        connection.execute(f"CREATE TABLE {_FOREIGN} AS SELECT * FROM storage_domains WHERE 0")
        connection.executemany(f"INSERT INTO {_FOREIGN} VALUES (?, ?, ?)", foreign)
        connection.execute(
            f"CREATE TEMP TABLE xbot_v3_owners AS SELECT counts.* FROM storage_scope_owners AS counts "
            f"JOIN {_FOREIGN} AS legacy USING (owner)"
        )
    connection.execute("DROP TABLE storage_scope_owners")
    connection.execute("DROP TABLE storage_domains")
    for model in (DomainRecord, ScopeOwner):
        for sql, args in ddl(model):
            connection.execute(sql, args)
    if foreign:
        connection.executemany(
            "INSERT INTO storage_domains VALUES (?, ?)",
            ((owner, sha256(definition.encode()).digest()) for owner, _, definition in foreign),
        )
        connection.execute("INSERT INTO storage_scope_owners SELECT * FROM xbot_v3_owners")

    for owner, models in target_models.items():
        if owner not in known:
            continue
        digest, statements = owner_schema(owner, models)
        connection.execute("INSERT INTO storage_domains VALUES (?, ?)", (owner, digest))
        for statement in statements:
            connection.execute(statement)
        for model in models:
            table = model._meta.table_name
            if table in copies and table != _CHECKPOINT:
                _copy_rows(connection, model, copies[table])

    if "agentloop" in known:
        _upgrade_rollouts(
            connection, paths, target_models["agentloop"], copies.get(_CHECKPOINT), backups
        )


def _drop_tables(connection, names):
    references = {
        table: {row[2] for row in connection.execute(f"PRAGMA foreign_key_list({quoted(table)})")}
        & names - {table}
        for table in names
    }
    while references:
        parents = set().union(*references.values())
        leaves = references.keys() - parents
        if not leaves:
            raise OperationError(
                "migration_schema", "Built-in format-3 tables have cyclic foreign keys."
            )
        for table in sorted(leaves):
            connection.execute(f"DROP TABLE {quoted(table)}")
            del references[table]


def _copy_rows(connection, model, source):
    table = model._meta.table_name
    columns = tuple(field.column_name for field in model._meta.sorted_fields)
    target = f"INSERT INTO {quoted(table)} ({', '.join(map(quoted, columns))})"
    if table == _ARTIFACTS:
        projection = ", ".join(
            column
            if column in {"_scope", "id"}
            else f"json_extract(CAST(body AS TEXT), '$.{column}')"
            for column in columns
        )
    elif table == "data:session:threads":
        projection = ", ".join(
            f"json_extract(selection, '$.{column}')"
            if column.endswith("_override")
            else quoted(column)
            for column in columns
        )
    elif table == "data:jobs:jobs":
        fields = {"id", "created", "output", "exit_code", "_scope"}
        projection = ", ".join(
            "CAST(output AS TEXT)"
            if column == "output"
            else quoted(column)
            if column in fields
            else f"json_extract(CAST(view AS TEXT), '$.{column}')"
            for column in columns
        )
    elif table == "data:permissions:grants":
        projection = "_scope, id, CAST(rules AS TEXT)"
    elif table == "data:teams:receipts":
        projection = "_scope, id, action, digest, CAST(result AS TEXT)"
    else:
        projection = ", ".join(map(quoted, columns))
    connection.execute(f"{target} SELECT {projection} FROM {source}")


def _upgrade_rollouts(connection, paths, models, checkpoint, backups):
    domain = Domain(None, "agentloop", models, ())
    scopes = connection.execute(
        "SELECT id, session, thread FROM storage_scopes WHERE thread <> '' ORDER BY id"
    )
    for identity, session, thread in scopes:
        scope = ThreadScope(session, thread)
        path = paths.session(session).thread(thread).root / "rollout.jsonl"
        old = (
            connection.execute(
                f"SELECT offset FROM {checkpoint} WHERE _scope = ? AND id = 1",
                (identity,),
            ).fetchone()
            if checkpoint
            else None
        )
        through = old[0] if old is not None else 0
        if path.exists() or path.is_symlink():
            tx = Transaction(domain, scope, identity, connection, True)
            backups.rewrite(
                path, lambda staged: _rewrite_rollout(path, staged, through, domain, scope, tx)
            )
        elif through:
            raise OperationError("rollout_missing", f"Missing rollout for {session}/{thread}")


def _rewrite_rollout(path, staged, committed, domain, scope, tx):
    from XBotv2.agentloop.api.rollout import RolloutBatch
    from XBotv2.agentloop.impl.storage import ConversationStore

    old_log = Jsonl(path)
    with old_log._open(0) as source:
        first = source.readline(MAX_BATCH_BYTES + 1)
        if not first:
            if committed:
                raise OperationError("rollout_missing", f"Missing committed rollout at {path}")
            return False
        if not committed and len(first) < MAX_BATCH_BYTES and not first.endswith(b"\n"):
            return True
        first_batch = _decode_line(first, path, 0)
        source.seek(0)
        imported = first_batch["version"] == 2
        log = old_log if imported else Jsonl(staged)
        journal = ConversationStore(domain, scope, None, log).journal
        with staged.open("wb") as target:
            offset = sequence = last = old_sequence = 0
            while line := source.readline(MAX_BATCH_BYTES + 1):
                if (
                    not line.endswith(b"\n")
                    and len(line) < MAX_BATCH_BYTES
                    and last >= committed
                    and not imported
                ):
                    break
                batch = _decode_line(line, path, last)
                old_sequence += 1
                if batch["sequence"] != old_sequence or batch["version"] != first_batch["version"]:
                    raise OperationError(
                        "rollout_corrupt", f"Invalid batch sequence at {path}:{last}"
                    )
                last += len(line)
                if imported:
                    converted = RolloutBatch.model_validate(batch)
                    body = line
                else:
                    events = tuple(
                        event
                        for old_event in batch["events"]
                        for event in _convert_event(tx, old_event)
                    )
                    if not events:
                        continue
                    converted = RolloutBatch(
                        sequence=sequence + 1, timestamp=batch["timestamp"], events=events
                    )
                    body = converted.model_dump_json().encode() + b"\n"
                    if len(body) > MAX_BATCH_BYTES:
                        raise OperationError(
                            "rollout_corrupt", f"Converted batch is too large at {path}:{last}"
                        )
                    target.write(body)
                    target.flush()
                end = offset + len(body)
                journal._project_batch(tx, converted, offset, end)
                sequence, offset = converted.sequence, end
            if not imported and last < committed:
                raise OperationError("rollout_missing", f"Missing committed prefix at {path}")
            if sequence:
                journal._advance(tx, 0, offset, sequence)
    return not imported


def _decode_line(line, path, offset):
    try:
        if len(line) > MAX_BATCH_BYTES or not line.endswith(b"\n"):
            raise ValueError("invalid batch size or missing newline")
        value = json.loads(line)
        if (
            not isinstance(value, dict)
            or value.get("version") not in (1, 2)
            or not value.get("events")
        ):
            raise ValueError("unrecognized batch")
        return value
    except ValueError as error:
        raise OperationError("rollout_corrupt", f"Invalid batch at {path}:{offset}") from error


def _convert_event(tx, event):
    from XBotv2.agentloop.api.rollout import RequestStarted
    from XBotv2.agentloop.impl.request_trace import reuse_literals
    from XBotv2.agentloop.impl.storage import _by_turn, _record

    kind = event["kind"]
    if kind == "execution_updated":
        item = event["execution"]
        turn = item["turn_id"]
        previous = _record(tx, _by_turn(tx, turn))
        if previous is None:
            yield {"kind": "execution_started", "turn_id": turn, "input_ids": item["input_ids"]}
        else:
            seen = set(previous.input_ids)
            new_inputs = tuple(identity for identity in item["input_ids"] if identity not in seen)
            if new_inputs:
                yield {"kind": "execution_inputs_added", "turn_id": turn, "input_ids": new_inputs}
        if item["status"] != "running" and (previous is None or previous.status == "running"):
            yield {
                "kind": "execution_finished",
                "turn_id": turn,
                "status": item["status"],
                "final_message_id": item.get("final_message_id"),
            }
    elif kind == "model_requested":
        yield {
            "kind": "request_header_changed",
            "selection": event["selection"],
            "tools": event["tools"],
        }
        context = []
        system = None
        revision = None
        for component in event["context"]:
            if component["kind"] == "history":
                revision = component["revision"]
                context.append({"kind": "history_span", "start": 0, "stop": component["count"]})
            elif not context and component["message"]["role"] == "system" and system is None:
                system = component["message"]
            else:
                context.append(component)
        yield {"kind": "system_prompt_changed", "message": system}
        yield from _convert_event(
            tx,
            {
                "kind": "request_started",
                "context": context,
                "history_revision": revision,
                **{
                    key: event[key]
                    for key in ("turn", "step", "response_id", "turn_id", "estimated_input_tokens")
                },
            },
        )
    elif kind == "request_started":
        request = RequestStarted.model_validate(event)
        yield reuse_literals(tx, request)
    else:
        yield event
