"""Agentloop owns typed rollout facts and all conversation projections."""

import json
from pydantic import TypeAdapter
from XBotv2.core.api.artifacts import ArtifactRef
from XBotv2.core.api.messages import ToolMessage
from XBotv2.core.api.parts import MediaPart
from XBotv2.core.api.timing import message_stats
from XBotv2.core.api.tools import ToolCall, ToolSucceeded, ToolFailed
from XBotv2.core.api.messages import (
    AssistantMessage,
    ConversationMessage,
    HumanInputMessage,
    RuntimeNoticeMessage,
)
from XBotv2.agentloop.api.contracts import InboxItem
from XBotv2.persistence.api.models import StreamCorrupt

MESSAGE = TypeAdapter(ConversationMessage)


def _one(sql, query, parameters=()):
    rows = sql.execute(query, parameters)
    return rows[0] if rows else None


def _all(sql, query, parameters=()):
    return sql.execute(query, parameters)


def _many(sql, query, parameters):
    for row in parameters:
        sql.execute(query, row)


def _changed(sql, query, parameters=()):
    sql.execute(query, parameters)
    return sql.changed


def _retarget(connection, thread, input_id, target, sequence):
    connection.execute(
        "UPDATE input_facts SET target=? WHERE thread_id=? AND input_id=?",
        (target, thread, input_id),
    )
    if (
        _changed(
            connection,
            "UPDATE inbox SET delivery=?,order_key=? WHERE thread_id=? AND input_id=?",
            (target, sequence, thread, input_id),
        )
        != 1
    ):
        raise StreamCorrupt("Retargeted input is not pending")


def _order(connection, table, thread):
    return _one(
        connection,
        f"SELECT COALESCE(MAX(order_key),0)+1 FROM {table} WHERE thread_id=?",
        (thread,),
    )[0]


def _add_message(connection, thread, message_id, record_id, ordinal=0):
    connection.execute(
        "INSERT INTO message_refs VALUES(?,?,?,?)",
        (thread, message_id, record_id, ordinal),
    )
    connection.execute(
        "UPDATE history_state SET surface_version=surface_version+1 WHERE thread_id=?",
        (thread,),
    )
    for table in ("surface", "transcript"):
        connection.execute(
            f"INSERT INTO {table} VALUES(?,?,?)",
            (thread, _order(connection, table, thread), message_id),
        )



def _index_tool_calls(connection, thread, message):
    if isinstance(message, AssistantMessage):
        _many(
            connection,
            "INSERT INTO tool_call_owners VALUES(?,?,?)",
            ((thread, str(part.id), str(message.id)) for part in message.parts if isinstance(part, ToolCall)),
        )


def _index_message_timing(connection, thread, message):
    if isinstance(message, (AssistantMessage, ToolMessage)):
        timing = message_stats(message)
        connection.execute(
            "INSERT INTO message_timing VALUES(?,?,?,?,?,?,?,?,?)",
            (
                thread,
                message.id,
                timing.steps,
                timing.llm_ms,
                timing.tool_ms,
                timing.ttft_ms,
                timing.ttft_steps,
                timing.decode_ms,
                timing.decode_tokens,
            ),
        )


def _replace(connection, table, thread, sources, replacements):
    if not sources:
        raise StreamCorrupt("Replacement has no sources")
    # References only, never archived bodies. Most operations touch W; the
    # transcript range is located by its first identity and checked in SQL.
    first = _one(
        connection,
        f"SELECT order_key FROM {table} WHERE thread_id=? AND record_id=?",
        (thread, sources[0]),
    )
    if first is None:
        raise StreamCorrupt(f"{table} source is not current")
    start = first[0]
    checked = 0
    after = start - 1
    end = start - 1
    while checked < len(sources):
        current = _all(
            connection,
            f"SELECT order_key,record_id FROM {table} WHERE thread_id=? AND order_key>? ORDER BY order_key LIMIT ?",
            (thread, after, min(256, len(sources) - checked)),
        )
        if (
            not current
            or [row[1] for row in current] != sources[checked : checked + len(current)]
        ):
            raise StreamCorrupt(f"{table} replacement sources are not contiguous")
        checked += len(current)
        after = current[-1][0]
        end = after
    connection.execute(
        f"DELETE FROM {table} WHERE thread_id=? AND order_key BETWEEN ? AND ?",
        (thread, start, end),
    )
    # Offset then renumber only following references, without fetching H.
    shift = len(replacements) - (end - start + 1)
    connection.execute(
        f"UPDATE {table} SET order_key=-order_key WHERE thread_id=? AND order_key>?",
        (thread, end),
    )
    connection.execute(
        f"UPDATE {table} SET order_key=-order_key+? WHERE thread_id=? AND order_key<0",
        (shift, thread),
    )
    _many(
        connection,
        f"INSERT INTO {table} VALUES(?,?,?)",
        ((thread, start + i, value) for i, value in enumerate(replacements)),
    )


def _replace_transcript(connection, thread, sources, replacements):
    marks = ",".join("(?)" for _ in sources)
    cte = f"""WITH RECURSIVE initial(id) AS (VALUES {marks}),
    ancestry(id) AS (SELECT id FROM initial UNION ALL SELECT l.source_id FROM lineage l JOIN ancestry a ON l.summary_id=a.id WHERE l.thread_id=?),
    leaves(id) AS (SELECT id FROM ancestry WHERE NOT EXISTS(SELECT 1 FROM lineage WHERE thread_id=? AND summary_id=ancestry.id)) """
    parameters = (*sources, thread, thread)
    count = _one(connection, cte + "SELECT COUNT(*) FROM leaves", parameters)[0]
    row = _one(
        connection,
        cte
        + "SELECT MIN(t.order_key),MAX(t.order_key),COUNT(*) FROM transcript t JOIN leaves l ON t.record_id=l.id WHERE t.thread_id=?",
        (*parameters, thread),
    )
    start, end, found = row
    if not count or found != count or end - start + 1 != count:
        raise StreamCorrupt("Transcript ancestry is missing or not contiguous")
    connection.execute(
        "DELETE FROM transcript WHERE thread_id=? AND order_key BETWEEN ? AND ?",
        (thread, start, end),
    )
    shift = len(replacements) - count
    connection.execute(
        "UPDATE transcript SET order_key=-order_key WHERE thread_id=? AND order_key>?",
        (thread, end),
    )
    connection.execute(
        "UPDATE transcript SET order_key=-order_key+? WHERE thread_id=? AND order_key<0",
        (shift, thread),
    )
    _many(
        connection,
        "INSERT INTO transcript VALUES(?,?,?)",
        ((thread, start + i, value) for i, value in enumerate(replacements)),
    )


def _index_artifacts(sql, thread, refs, media=()):
    for ref in (*refs, *media):
        sql.execute(
            "INSERT OR REPLACE INTO conversation_artifacts VALUES(?,?,?)",
            (thread, ref.id, ref.model_dump_json()),
        )


def _message_artifacts(sql, thread, message):
    if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
        _index_artifacts(
            sql, thread, message.artifacts,
            tuple(part.artifact for part in message.parts if isinstance(part, MediaPart)),
        )
    elif isinstance(message, ToolMessage) and isinstance(
        message.outcome, (ToolSucceeded, ToolFailed)
    ):
        _index_artifacts(sql, thread, message.outcome.output.artifacts,
                         tuple(part.artifact for part in message.outcome.output.parts if isinstance(part, MediaPart)))


def project(connection, thread, records):
    for record, offset, length in records:
        seq, identity, kind, data = (
            record["seq"],
            record["id"],
            record["kind"],
            record["data"],
        )
        if kind == "artifact_referenced":
            _index_artifacts(connection, thread, (ArtifactRef.model_validate(data["artifact"]),))
        elif kind == "input_accepted":
            item = InboxItem.model_validate(data["item"])
            _index_artifacts(connection, thread, item.input.artifacts, item.input.media)
            connection.execute(
                "INSERT INTO input_facts VALUES(?,?,?,?,?,?,?)",
                (thread, item.id, seq, "pending", getattr(item.input, "source", None), getattr(item.input, "event", None), item.target.value),
            )
            connection.execute(
                "INSERT INTO input_ids VALUES(?,?,?,?,0)",
                (thread, item.id, identity, identity),
            )
            connection.execute(
                "INSERT INTO inbox VALUES(?,?,?,?,?,?,?)",
                (
                    item.id,
                    thread,
                    item.target.value,
                    item.input.kind,
                    getattr(item.input, "source", ""),
                    identity,
                    seq,
                ),
            )
        elif kind == "input_edited":
            _index_artifacts(
                connection, thread,
                tuple(ArtifactRef.model_validate(ref) for ref in data["artifacts"]),
                tuple(ArtifactRef.model_validate(ref) for ref in data.get("media") or ()),
            )
            row = _one(
                connection,
                "SELECT current_record,retired FROM input_ids WHERE thread_id=? AND input_id=?",
                (thread, data["input_id"]),
            )
            if row is None or row[1] or row[0] != data["previous"]:
                raise StreamCorrupt("Edit does not refer to the current pending input")
            if not (data["content"].strip() or data["artifacts"] or data.get("media")):
                raise StreamCorrupt("Empty input edit")
            connection.execute(
                "UPDATE input_ids SET current_record=? WHERE thread_id=? AND input_id=?",
                (identity, thread, data["input_id"]),
            )
            connection.execute(
                "UPDATE inbox SET body_ref=? WHERE thread_id=? AND input_id=?",
                (identity, thread, data["input_id"]),
            )
            if target := data.get("target"):
                _retarget(connection, thread, data["input_id"], target, seq)
        elif kind == "input_retargeted":
            _retarget(connection, thread, data["input_id"], data["target"], seq)
        elif kind == "fork_boundary":
            if data.get("discard_pending") is not True:
                raise StreamCorrupt("Invalid fork boundary pending-input selection")
            if _one(connection, """
                SELECT 1 FROM inbox AS i
                LEFT JOIN input_ids AS ids ON ids.thread_id=i.thread_id AND ids.input_id=i.input_id
                WHERE i.thread_id=? AND (ids.input_id IS NULL OR ids.retired!=0) LIMIT 1
            """, (thread,)) is not None:
                raise StreamCorrupt("Fork boundary found an invalid pending input")
            connection.execute(
                "UPDATE input_facts SET status='discarded' WHERE thread_id=? AND input_id IN "
                "(SELECT input_id FROM inbox WHERE thread_id=?)", (thread, thread),
            )
            connection.execute(
                "UPDATE input_ids SET retired=1 WHERE thread_id=? AND input_id IN "
                "(SELECT input_id FROM inbox WHERE thread_id=?)", (thread, thread),
            )
            connection.execute("DELETE FROM inbox WHERE thread_id=?", (thread,))
        elif kind in (
            "input_removed",
            "inputs_discarded",
            "inputs_consumed",
            "import_boundary",
        ):
            for input_id in data["input_ids"]:
                status = {"input_removed": "removed", "inputs_discarded": "discarded", "inputs_consumed": "consumed", "import_boundary": "discarded"}[kind]
                connection.execute("UPDATE input_facts SET status=? WHERE thread_id=? AND input_id=?", (status, thread, input_id))
                if (
                    _one(
                        connection,
                        "SELECT 1 FROM input_ids WHERE thread_id=? AND input_id=?",
                        (thread, input_id),
                    )
                    is None
                ):
                    raise StreamCorrupt("Retired input does not exist")
                connection.execute(
                    "DELETE FROM inbox WHERE thread_id=? AND input_id=?",
                    (thread, input_id),
                )
                connection.execute(
                    "UPDATE input_ids SET retired=1 WHERE thread_id=? AND input_id=?",
                    (thread, input_id),
                )
        elif kind == "input_committed":
            current = _one(
                connection,
                "SELECT current_record,retired FROM input_ids WHERE thread_id=? AND input_id=?",
                (thread, data["input_id"]),
            )
            connection.execute("UPDATE input_facts SET status='consumed' WHERE thread_id=? AND input_id=?", (thread, data["input_id"]))
            if current is None or current[1] or current[0] != data["body_ref"]:
                raise StreamCorrupt("Committed input is not pending/current")
            projection = data["projection"]
            _index_artifacts(
                connection, thread,
                tuple(ArtifactRef.model_validate(ref) for ref in projection.get("artifacts", ())),
            )
            _add_message(connection, thread, data["input_id"], identity)
            connection.execute(
                "DELETE FROM inbox WHERE thread_id=? AND input_id=?",
                (thread, data["input_id"]),
            )
            connection.execute(
                "UPDATE input_ids SET retired=1 WHERE thread_id=? AND input_id=?",
                (thread, data["input_id"]),
            )
        elif kind == "message":
            message = MESSAGE.validate_python(data["message"])
            _message_artifacts(connection, thread, message)
            _index_tool_calls(connection, thread, message)
            _index_message_timing(connection, thread, message)
            _add_message(connection, thread, message.id, identity)
            if isinstance(message, (HumanInputMessage, RuntimeNoticeMessage)):
                connection.execute(
                    "INSERT INTO input_ids VALUES(?,?,?,?,1)",
                    (thread, message.id, identity, identity),
                )
        elif kind == "surface_replaced":
            replacements = [
                MESSAGE.validate_python(value) for value in data["messages"]
            ]
            for ordinal, message in enumerate(replacements):
                _message_artifacts(connection, thread, message)
                _index_tool_calls(connection, thread, message)
                _index_message_timing(connection, thread, message)
                connection.execute(
                    "INSERT INTO message_refs VALUES(?,?,?,?)",
                    (thread, message.id, identity, ordinal),
                )
            ids = [message.id for message in replacements]
            _replace(connection, "surface", thread, data["source_ids"], ids)
            if data["preserve_transcript"]:
                if len(ids) != 1:
                    raise StreamCorrupt("Preserving replacement requires one summary")
                _many(
                    connection,
                    "INSERT INTO lineage VALUES(?,?,?,?)",
                    (
                        (thread, ids[0], i, source)
                        for i, source in enumerate(data["source_ids"])
                    ),
                )
            else:
                _replace_transcript(connection, thread, data["source_ids"], ids)
                connection.execute(
                    "UPDATE history_state SET transcript_revision=transcript_revision+1 WHERE thread_id=?",
                    (thread,),
                )
            connection.execute(
                "UPDATE history_state SET surface_revision=surface_revision+1,surface_version=surface_version+1 WHERE thread_id=?",
                (thread,),
            )
        elif kind == "execution_started":
            _many(connection, "INSERT INTO execution_inputs VALUES(?,?,?)", ((thread, input_id, data["turn_id"]) for input_id in data["input_ids"]))
            connection.execute(
                "INSERT INTO executions VALUES(?,?,?,?,?,?)",
                (thread, data["turn_id"], seq, json.dumps(data["input_ids"]), "running", None),
            )
        elif kind == "execution_ended":
            _many(connection, "INSERT OR IGNORE INTO execution_inputs VALUES(?,?,?)", ((thread, input_id, data["turn_id"]) for input_id in data["input_ids"]))
            if not _changed(connection, "UPDATE executions SET input_ids=?,status=?,final_message_id=? WHERE thread_id=? AND turn_id=? AND status='running'",
                            (json.dumps(data["input_ids"]), data["status"], data["final_message_id"], thread, data["turn_id"])):
                raise StreamCorrupt("Execution ended without a unique running execution")
        elif kind == "turn_started":
            if (
                _one(
                    connection,
                    "SELECT 1 FROM message_refs WHERE stream_id=? AND message_id=?",
                    (thread, data["input_id"]),
                )
                is None
            ):
                raise StreamCorrupt("Turn starts before its input is committed")
            connection.execute(
                "INSERT INTO turn_starts VALUES(?,?)", (thread, data["input_id"])
            )
            connection.execute(
                "UPDATE history_state SET turn_count=turn_count+1 WHERE thread_id=?",
                (thread,),
            )
        elif kind == "event":
            event = data["event"]
            transaction = event["transaction"]
            if event["kind"] == "transaction_started":
                connection.execute(
                    "INSERT INTO open_transactions VALUES(?,?,?)",
                    (thread, transaction["kind"], transaction["id"]),
                )
            elif event["kind"] == "transaction_ended":
                connection.execute(
                    "DELETE FROM open_transactions WHERE thread_id=? AND kind=? AND transaction_id=?",
                    (thread, transaction["kind"], transaction["id"]),
                )
            else:
                raise StreamCorrupt("Invalid durable event")
        else:
            raise StreamCorrupt(f"Unknown rollout kind: {kind}")
