"""Index the most recent main-thread conversation in each session."""

from datetime import datetime, timezone
import json
import logging

from XBotv2.core.api.errors import OperationError
from XBotv2.persistence.impl.jsonl import Jsonl

RELEASE = "0.0.3"
STORAGE_FROM, STORAGE_TO = 4, 5
_SESSION_DIGEST = bytes.fromhex("8169e979a8839510b62612af12b547a4a83a6d5fe15bd69a76bd2c9bfafd64bf")


def upgrade(connection, paths, _workspace, _backups):
    owners = {row[0] for row in connection.execute("SELECT owner FROM storage_domains")}
    if "session" not in owners:
        return
    connection.execute("""ALTER TABLE "data:session:sessions"
                          ADD COLUMN last_interaction_at TEXT NOT NULL DEFAULT ''""")
    if "agentloop" in owners:
        _backfill(connection, paths)
    connection.execute("DROP INDEX sessionrecord_workspace")
    connection.execute('CREATE INDEX sessionrecord_workspace_last_interaction_at '
                       'ON "data:session:sessions" (workspace, last_interaction_at)')
    connection.execute('CREATE INDEX sessionrecord_last_interaction_at '
                       'ON "data:session:sessions" (last_interaction_at)')
    connection.execute("UPDATE storage_domains SET schema_digest = ? WHERE owner = 'session'", (_SESSION_DIGEST,))


def _backfill(connection, paths):
    threads = connection.execute("""
        SELECT t.session, t.id, t.parent FROM storage_scopes t WHERE t.thread = 'main'
    """)
    for session, thread, parent in threads:
        # The transcript position index also covers unfinished turns.
        row = connection.execute("""
            SELECT coalesce(e.offset, m.offset), coalesce(e.batch_end, m.batch_end)
            FROM "data:agentloop:transcript" t
            JOIN "data:agentloop:messages" m USING (_scope, id)
            LEFT JOIN "data:agentloop:turn_ends" e USING (_scope, id)
            WHERE t._scope = ? ORDER BY t.position DESC LIMIT 1
        """, (thread,)).fetchone()
        if row is None:
            continue
        try:
            with Jsonl(paths.session(session).thread("main").rollout_file).indexed_reader(row[1]) as read:
                when = datetime.fromisoformat(json.loads(read(*row))["timestamp"])
                stamp = when.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (OSError, OperationError, ValueError, TypeError, KeyError) as exc:
            logging.getLogger(__name__).warning("Cannot date session %s: %s", session, exc)
            continue
        connection.execute('UPDATE "data:session:sessions" SET last_interaction_at = ? WHERE _scope = ?',
                           (stamp, parent))
