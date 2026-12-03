"""Indexed thread history owned by Jobs."""

from __future__ import annotations

import asyncio
from peewee import CompositeKey, FloatField, IntegerField, TextField

from XBotv2.core.api.artifacts import ArtifactRef, ArtifactStorePort
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.file_io import run_file_io
from XBotv2.jobs.api.contracts import Job, JobView, JobsPort, MAX_SUMMARY_CHARS
from XBotv2.jobs.impl.shell import ShellJobResult, read_output_page
from XBotv2.persistence.api.contracts import Change, PageRequest
from XBotv2.persistence.api.orm import DocumentField, Record, Repository
from XBotv2.session.api.storage import ThreadRepository

class JobRecord(Record):
    id = TextField()
    created = FloatField()
    kind = TextField()
    label = TextField()
    state = TextField()
    elapsed_ms = IntegerField()
    summary = TextField(null=True)
    output = DocumentField(ArtifactRef, null=True)
    exit_code = IntegerField(null=True)

    class Meta:
        table_name = "data:jobs:jobs"
        without_rowid = True
        primary_key = CompositeKey("scope", "id")
        indexes = ((("scope", "created", "id"), False),)


def _view(row):
    return JobView.model_validate({name: row[name] for name in JobView.model_fields})


class JobHistory:
    def __init__(self, store: Repository, thread: ThreadRepository) -> None:
        self._store = store
        self._thread = thread

    async def record(self, job: Job, view: JobView) -> None:
        result = job.result
        shell = result if isinstance(result, ShellJobResult) else None
        values = {
            **view.model_dump(exclude={"id"}),
            "label": view.label[:MAX_SUMMARY_CHARS],
            "output": shell.output_ref if shell is not None else None,
            "exit_code": shell.exit_code if shell is not None else None,
        }

        def write(tx):
            if view.state == "queued":
                tx.put(JobRecord, {"id": job.id, "created": job.created_at, **values})
            elif tx.update(JobRecord, (job.id,), values) == Change.MISSING:
                raise OperationError("job_history_missing", f"No saved start for {job.id}")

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
        def read(tx):
            jobs = tx.relation(JobRecord)
            view_fields = (getattr(jobs.c, name) for name in JobView.model_fields)
            query = jobs.select_from(jobs.c.created, *view_fields)
            return tx.page(query, PageRequest(20, 64 * 1024), order=("created", "id"), descending=True)

        page = await run_file_io(self._store.read, read)
        return tuple(map(_view, page.rows))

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
        row = await run_file_io(self._store.read, lambda tx: tx.get(JobRecord, (job_id,)))
        if row is None:
            return f"Unknown saved job: {job_id}", False
        message = summary(_view(row))
        if row["exit_code"] is not None:
            message += f"\nExit code: {row['exit_code']}"
        if row["output"] is None:
            return message, True
        page = await read_output_page(artifacts, row["output"], offset, 8192)
        if page.next_cursor is not None:
            return f"{message}\n{page.data}\nNext byte offset: {page.next_cursor}", True
        return f"{message}\n{page.data}", True
