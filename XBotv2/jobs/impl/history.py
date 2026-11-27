"""Indexed thread history owned by Jobs."""

from __future__ import annotations

import asyncio

from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.jobs.api.contracts import Job, JobView, JobsPort, MAX_SUMMARY_CHARS
from XBotv2.persistence.api.contracts import (
    Field,
    Index,
    Model,
    OwnerSchema,
    PageRequest,
    Query,
    ScopedStore,
    ValueType,
)
from XBotv2.session.api.storage import ThreadRepository

_FIELDS = (
    Field("id", ValueType.TEXT),
    Field("created", ValueType.FLOAT),
    Field("view", ValueType.BYTES),
    Field("output", ValueType.BYTES, nullable=True),
    Field("exit_code", ValueType.INT, nullable=True),
)
_JOBS = Model("jobs", "thread", _FIELDS, ("id",), (Index(("created", "id")),))
_RECENT = Query(
    "recent_jobs",
    "thread",
    "SELECT id, created, view FROM jobs",
    _FIELDS[:3],
    order=("created", "id"),
    descending=True,
)
SCHEMA = OwnerSchema("jobs", 1, (_JOBS,), (_RECENT,))


class JobHistory:
    def __init__(self, store: ScopedStore, thread: ThreadRepository) -> None:
        self._store = store
        self._thread = thread

    async def record(self, job: Job, view: JobView) -> None:
        describe = getattr(job.result, "tool_result", None)
        result = describe() if job.kind == "shell" and describe else None
        outputs = result.artifacts if result else ()
        view = view.model_copy(update={"label": view.label[:MAX_SUMMARY_CHARS]})
        values = {
            "view": view.model_dump_json().encode(),
            "output": outputs[0].model_dump_json().encode() if outputs else None,
            "exit_code": result.fields.get("exit_code") if result else None,
        }

        def write(tx):
            existing = tx.get(_JOBS, (job.id,))
            if existing is None:
                if view.state != "queued":
                    raise OperationError("job_history_missing", f"No saved start for {job.id}")
                tx.insert(_JOBS, {"id": job.id, "created": job.created_at, **values})
            else:
                tx.update(_JOBS, (job.id,), values)

        if view.state == "queued":
            await self._thread.ensure()
        for delay in (0.02, 0.05):
            try:
                await run_file_io(self._store.write, write)
            except OperationError as error:
                if error.code not in {"busy", "commit_unknown"}:
                    raise
                await asyncio.sleep(delay)
            else:
                return
        await run_file_io(self._store.write, write)

    async def recent(self) -> tuple[JobView, ...]:
        page = await run_file_io(
            self._store.read, lambda tx: tx.page(_RECENT, {}, PageRequest(20, 64 * 1024))
        )
        return tuple(JobView.model_validate_json(row["view"]) for row in page.rows)

    async def review(
        self, job_id: str, offset: int, *, live: JobsPort, artifacts: ArtifactStorePort
    ) -> tuple[str, bool]:
        def summary(view: JobView) -> str:
            state = view.state
            if state in {"queued", "running"} and live.get_or_none(view.id) is None:
                state = "interrupted" if state == "running" else "never_started"
            text = f"{view.id}  {state}  {view.label}"
            return f"{text}\n{view.summary}" if view.summary else text

        if not job_id:
            views = await self.recent()
            return "\n".join(map(summary, views)) or "No saved background jobs.", True
        row = await run_file_io(self._store.read, lambda tx: tx.get(_JOBS, (job_id,)))
        if row is None:
            return f"Unknown saved job: {job_id}", False
        message = summary(JobView.model_validate_json(row["view"]))
        if row["exit_code"] is not None:
            message += f"\nExit code: {row['exit_code']}"
        if row["output"] is None:
            return message, True
        ref = ArtifactRef.model_validate_json(row["output"])
        start = min(offset, ref.size)
        data = b"".join(
            [chunk async for chunk in artifacts.read_chunks(ref, offset=start, limit=8192)]
        )
        end = start + len(data)
        text = data.decode(errors="replace")
        if end < ref.size:
            text += f"\nNext byte offset: {end}"
        return f"{message}\n{text}", True
