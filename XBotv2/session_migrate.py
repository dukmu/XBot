"""CLI composition for migrating native Python session data."""

import json
import shutil
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.persistence.api.files import write_bytes_atomic
from XBotv2.persistence.api.migration import (
    BACKUP,
    migration_paths,
    publish_migration,
    snapshot_python_store,
    verify_migration,
    write_report,
)
from XBotv2.persistence.api.shared_store import init_store, open_session
from XBotv2.session.api.contracts import SESSIONS


async def _page_items(read, *arguments):
    cursor = None
    while True:
        page = await read(*arguments, cursor=cursor)
        for item in page.items:
            yield item
        cursor = page.next_cursor
        if cursor is None:
            break


async def _transfer(host, args, target: Path, backup: Path) -> list[dict]:
    catalog, archive = host.require(SESSIONS), host.require(ARCHIVE)
    sessions = [row async for row in _page_items(catalog.list_sessions)]
    if args.session and not any(row.session_id == args.session for row in sessions):
        raise ValueError(f"Unknown native session: {args.session}")
    transfers = []
    for row in sorted(sessions, key=lambda item: item.session_id):
        sid = row.session_id
        selected = not args.session or sid == args.session
        if row.unreadable and selected:
            raise ValueError(f"Cannot migrate damaged session: {sid}")
        native = [item async for item in _page_items(catalog.list_threads, sid)]
        if not native:
            transfers.append(_thread(sid, ""))
        mains = [item for item in native if item.kind == "main"]
        primary = min(
            mains,
            key=lambda item: (item.thread_id != "main", item.thread_id != "agent", item.thread_id),
            default=None,
        )
        for item in native:
            tid = item.thread_id
            if item.kind != "main" or not selected:
                transfers.append(_thread(sid, tid))
                continue
            identity = (
                sid
                if item == primary
                else "migrated-" + sha256(f"{sid}\0{tid}".encode()).hexdigest()
            )
            document = await archive.read_workset(
                sid, tid, target / "blobs" / "sha256", allow_empty=True
            )
            document.update(source_session=identity, source_thread="main")
            if args.provider and args.provider != document["provider"]:
                document.update(provider=args.provider, model="")
            workspace = Path(
                args.workspace or item.workspace_root or row.workspace_root or Path.cwd()
            ).resolve()
            with open_session(target, identity, create=True) as shared:
                shared.replace_history("import", document, workspace)
            config = backup / "sessions" / sid / "config.yaml"
            if config.is_file():
                write_bytes_atomic(
                    target / "sessions" / identity / "config.yaml", config.read_bytes()
                )
            transfers.append(_thread(sid, tid, identity, len(document["messages"])))
    return transfers


def _thread(session_id: str, thread_id: str, target_session: str = "", messages: int = 0) -> dict:
    return dict(
        session_id=session_id,
        thread_id=thread_id,
        state="migrated" if target_session else "archived",
        target_session=target_session,
        messages=messages,
    )


async def run_migration(args, source: Path, open_runtime) -> int:
    phase = str(args.archive or "")
    if phase == "verify" and args.destination is None:
        verified, files = verify_migration(source)
        print(
            f"Verified {verified.sessions} session(s), {verified.records} record(s), {verified.objects} object(s)."
        )
        if verified.pending:
            print(f"{verified.pending} pending operation(s) will be recovered when opened.")
        print(f"Verified {files} native backup file(s).")
        return 0
    if phase not in {"plan", "apply"} or args.destination is None:
        raise ValueError(
            "Use session migrate plan|apply DEST --data-dir SOURCE or session migrate verify --data-dir DEST"
        )
    source, destination = migration_paths(source, args.destination)
    with TemporaryDirectory(prefix=".xbot-migration-", dir=destination.parent) as scratch:
        temporary = Path(scratch)
        target, working = temporary / "store", temporary / "reading"
        target.mkdir(mode=0o700)
        init_store(target)
        backup = target / BACKUP
        files = snapshot_python_store(source, backup)
        shutil.copytree(backup, working)
        # Inspect the copy using bundled plugins and an independent settings root.
        host = await open_runtime(paths=RuntimePaths(working, settings_root=temporary / "settings"))
        try:
            threads = await _transfer(host, args, target, backup)
        finally:
            await host.stop()
        overlay = backup / "config" / "plugins.yaml"
        if overlay.is_file():
            write_bytes_atomic(target / "config" / "plugins.yaml", overlay.read_bytes())
        report = write_report(target, source, "python", files, threads)
        if phase == "apply":
            publish_migration(target, destination)
        print(
            json.dumps(
                {key: value for key, value in report.items() if key != "files"},
                ensure_ascii=False,
                indent=2,
            )
        )
    return 0
