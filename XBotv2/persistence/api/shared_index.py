"""Bounded, rebuildable lookups for records in the shared journal."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
import json
from pathlib import Path
import sqlite3

from XBotv2.core.api.domain import ModelTiming, TokenCounters, ToolTiming
from XBotv2.core.api.timing import SessionStats, model_step_stats


_STAT_FIELDS = (
    "turns",
    "steps",
    "llm_ms",
    "tool_ms",
    "ttft_ms",
    "ttft_steps",
    "decode_ms",
    "decode_tokens",
)
_ZERO_STATS = (0, 0, 0.0, 0.0, 0.0, 0, 0.0, 0)


def _message_statistics(raw: dict) -> tuple:
    kind = raw.get("kind")
    if kind == "human_input" and not raw.get("steering"):
        return (1, *_ZERO_STATS[1:])
    try:
        if kind == "assistant":
            exchange = raw["exchange"]
            timing = ModelTiming.model_validate(exchange["timing"])
            counters = TokenCounters.model_validate(exchange["usage"]["counters"])
            stats = model_step_stats(timing, counters.output)
            return tuple(getattr(stats, name) for name in _STAT_FIELDS)
        if kind == "tool":
            timing = ToolTiming.model_validate(raw["timing"])
            return (0, 0, 0.0, timing.duration_ms, *_ZERO_STATS[4:])
    except (KeyError, TypeError, ValueError):
        # Message bodies are validated by the archive reader and the offline verifier.
        pass
    return _ZERO_STATS


class SharedJournalIndex:
    def __init__(self, journal: Path):
        # SQLite owns the temporary file. The journal remains the durable source.
        self.db = sqlite3.connect("")
        try:
            self.db.executescript("""
                PRAGMA temp_store = FILE;
                PRAGMA cache_size = -2048;
                PRAGMA journal_mode = OFF;
                CREATE TABLE message (
                    thread TEXT NOT NULL, position INTEGER NOT NULL,
                    id TEXT, offset INTEGER NOT NULL, ordinal INTEGER NOT NULL,
                    turns INTEGER, steps INTEGER, llm_ms REAL, tool_ms REAL,
                    ttft_ms REAL, ttft_steps INTEGER, decode_ms REAL, decode_tokens INTEGER,
                    PRIMARY KEY(thread, position)
                ) WITHOUT ROWID;
                CREATE INDEX message_id ON message(thread, id, position);
                CREATE TABLE tool_call (
                    thread TEXT NOT NULL, position INTEGER NOT NULL, id TEXT NOT NULL,
                    PRIMARY KEY(thread, position, id)
                ) WITHOUT ROWID;
                CREATE INDEX tool_call_id ON tool_call(thread, id, position);
                CREATE TABLE completed (
                    thread TEXT NOT NULL, id TEXT NOT NULL,
                    PRIMARY KEY(thread, id)
                ) WITHOUT ROWID;
                CREATE TABLE main_input (
                    id TEXT PRIMARY KEY, accepted INTEGER NOT NULL,
                    terminal INTEGER, turn INTEGER NOT NULL
                ) WITHOUT ROWID;
                """)
            self._journal = journal.open("rb")
        except BaseException:
            self.db.close()
            raise

    def close(self) -> None:
        self._journal.close()
        self.db.close()

    def replace(
        self, thread: str, prefix: int, previous_count: int, suffix: list[dict], offset: int
    ) -> ChildMessages:
        if prefix < previous_count:
            self.db.execute("DELETE FROM message WHERE thread=? AND position>=?", (thread, prefix))
            self.db.execute(
                "DELETE FROM tool_call WHERE thread=? AND position>=?", (thread, prefix)
            )

        def message_rows():
            for ordinal, message in enumerate(suffix):
                identity = message.get("id")
                yield (
                    thread,
                    prefix + ordinal,
                    identity if isinstance(identity, str) else None,
                    offset,
                    ordinal,
                    *_message_statistics(message),
                )

        self.db.executemany(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", message_rows()
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO tool_call VALUES (?, ?, ?)",
            (
                (thread, prefix + ordinal, part["id"])
                for ordinal, message in enumerate(suffix)
                if message.get("kind") == "assistant" and isinstance(message.get("parts"), list)
                for part in message["parts"]
                if isinstance(part, dict)
                and isinstance(part.get("id"), str)
                and part.get("kind", part.get("type")) == "tool_call"
            ),
        )
        return ChildMessages(self, thread, prefix + len(suffix))

    def completed(self, key: tuple[str, str]) -> bool:
        return (
            self.db.execute("SELECT 1 FROM completed WHERE thread=? AND id=?", key).fetchone()
            is not None
        )

    def complete(self, key: tuple[str, str]) -> None:
        self.db.execute("INSERT INTO completed VALUES (?, ?)", key)

    def main_input(self, identity: str) -> tuple[int, int | None, int] | None:
        return self.db.execute(
            "SELECT accepted, terminal, turn FROM main_input WHERE id=?",
            (identity,),
        ).fetchone()

    def accept_main(self, identity: str, offset: int) -> None:
        self.db.execute("INSERT INTO main_input VALUES (?, ?, NULL, 0)", (identity, offset))

    def finish_main(self, identity: str, offset: int, turn: int) -> None:
        self.db.execute(
            "UPDATE main_input SET terminal=?, turn=? WHERE id=?", (offset, turn, identity)
        )

    def messages_at(self, offset: int) -> list[dict]:
        self._journal.seek(offset)
        return json.loads(self._journal.readline())["payload"]["workset"]["messages"]


class ChildMessages(Sequence[dict]):
    def __init__(self, index: SharedJournalIndex, thread: str, count: int):
        self._index = index
        self._thread = thread
        self._count = count

    def __len__(self) -> int:
        return self._count

    def position(self, message_id: str) -> int | None:
        row = self._index.db.execute(
            "SELECT position FROM message WHERE thread=? AND id=? ORDER BY position DESC LIMIT 1",
            (self._thread, message_id),
        ).fetchone()
        return row[0] if row is not None else None

    def statistics(self) -> SessionStats:
        fields = ", ".join(f"SUM({name})" for name in _STAT_FIELDS)
        row = self._index.db.execute(
            f"SELECT {fields} FROM message WHERE thread=?", (self._thread,)
        ).fetchone()
        return SessionStats(
            **{
                name: value if value is not None else default
                for name, value, default in zip(_STAT_FIELDS, row, _ZERO_STATS, strict=True)
            }
        )

    def tool_owner(self, call_id: str, before: int) -> dict | None:
        row = self._index.db.execute(
            "SELECT position FROM tool_call WHERE thread=? AND id=? AND position<? "
            "ORDER BY position DESC LIMIT 1",
            (self._thread, call_id, before),
        ).fetchone()
        return self[row[0]] if row is not None else None

    def __getitem__(self, index):
        if isinstance(index, slice):
            start, stop, step = index.indices(len(self))
            if step == 1:
                return list(self.window(start, stop))
            return [self[position] for position in range(start, stop, step)]
        position = index if index >= 0 else index + len(self)
        if not 0 <= position < len(self):
            raise IndexError(index)
        return next(self.window(position, position + 1))

    def __iter__(self) -> Iterator[dict]:
        return self.window(0, len(self))

    def __reversed__(self) -> Iterator[dict]:
        return self.window(0, len(self), reverse=True)

    def window(self, start: int, stop: int, *, reverse: bool = False) -> Iterator[dict]:
        direction = "DESC" if reverse else "ASC"
        previous_offset = None
        messages = ()
        for offset, ordinal in self._index.db.execute(
            "SELECT offset, ordinal FROM message WHERE thread=? AND position>=? AND position<? "
            f"ORDER BY position {direction}",
            (self._thread, start, stop),
        ):
            if offset != previous_offset:
                messages = self._index.messages_at(offset)
                previous_offset = offset
            yield messages[ordinal]
