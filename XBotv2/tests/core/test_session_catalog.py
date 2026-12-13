"""Catalog resilience through the actual process/session owner."""

import asyncio
import sys

import pytest
import pytest_asyncio

from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.messages import HumanInputMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.runtime import open_runtime
from XBotv2.session.api.contracts import SESSIONS, OpenSession, SessionNotFound
from XBotv2.session.api.storage import ThreadFacts


async def _session(tmp_path, manager, session_id):
    scope = await manager.open(
        OpenSession(session_id, "main", str(tmp_path), None, "new", False, model_override=MockLLM())
    )
    await scope.require(LOOP_STATE).history.append(
        HumanInputMessage(id=f"input-{session_id}", parts=(TextPart(text=session_id),))
    )
    await manager.close_session(session_id)
    return manager.paths.session(session_id)


def _fail_metadata_for(monkeypatch, manager, session_id):
    read_row = manager._repository.row

    async def row(identity):
        if identity == session_id:
            raise OperationError("corrupt", "Unreadable session metadata")
        return await read_row(identity)

    monkeypatch.setattr(manager._repository, "row", row)


@pytest.mark.asyncio
async def test_list_sessions_keeps_an_unreadable_session_visible(
    tmp_path, caplog, manager, monkeypatch
):
    caplog.set_level("WARNING", logger="xbotv2.session")
    await _session(tmp_path, manager, "good")
    await _session(tmp_path, manager, "broken")
    catalog = manager._repository.catalog

    async def unreadable_row(*args):
        return tuple(
            {**row, "title": None} if row["id"] == "broken" else row
            for row in await catalog(*args)
        )

    monkeypatch.setattr(manager._repository, "catalog", unreadable_row)

    summaries = {summary.session_id: summary for summary in (await manager.list_sessions()).items}

    assert set(summaries) == {"good", "broken"}
    assert summaries["good"].unreadable is False
    assert summaries["broken"].unreadable is True
    assert "session.catalog.unreadable" in caplog.text


async def test_catalog_replays_a_synced_first_message_without_opening_the_thread(
    tmp_path, manager, monkeypatch,
):
    session_id = "first-message"
    repository = manager._repository
    lease = repository.claim(session_id)
    try:
        thread = repository.thread(session_id, "main")
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path), title="Saved title"))
        store = manager._root.require(ARCHIVE)._store(session_id, "main", lease=lease)

        def interrupt(*_args):
            raise OSError("projection interrupted")

        with monkeypatch.context() as patch:
            patch.setattr(store.journal, "_advance", interrupt)
            with pytest.raises(OSError, match="projection interrupted"):
                await store.history.append((
                    HumanInputMessage(id="first", parts=(TextPart(text="Synced"),)),
                ), starts_turn=True)
        assert await store.journal.committed_position() == (0, 0)
    finally:
        repository.release(session_id, lease)

    summary, = (await manager.list_sessions()).items
    assert summary.title == "Saved title"
    assert summary.workspace_root == str(tmp_path)
    assert summary.thread_count == 1
    assert summary.status == "inactive"
    assert not summary.blank
    assert (await store.journal.committed_position())[1] == 1


@pytest.mark.asyncio
async def test_session_summary_still_reports_an_unreadable_session(tmp_path, manager, monkeypatch):
    await _session(tmp_path, manager, "broken")
    _fail_metadata_for(monkeypatch, manager, "broken")

    with pytest.raises(OperationError, match="Unreadable session metadata"):
        await manager.session_summary("broken")


@pytest.mark.asyncio
async def test_delete_session_does_not_read_the_trajectory(tmp_path, manager, monkeypatch):
    paths = await _session(tmp_path, manager, "broken")

    async def no_history(*args, **kwargs):
        pytest.fail("Deletion should not open conversation history")

    archive = manager._root.require(ARCHIVE)
    for method in ("surface", "trajectory_page", "message_count", "session_has_messages"):
        monkeypatch.setattr(archive, method, no_history)

    await manager.delete_session("broken")

    assert not paths.root.exists()


@pytest.mark.asyncio
async def test_mutating_a_missing_session_still_fails_clearly(tmp_path, manager):

    with pytest.raises(SessionNotFound):
        await manager.delete_session("absent")


@pytest_asyncio.fixture
async def manager(tmp_path):
    root = await open_runtime(paths=RuntimePaths.from_data_dir(tmp_path))
    try:
        yield root.require(SESSIONS)
    finally:
        await root.close()


async def test_unused_open_is_invisible_and_shutdown_removes_it(tmp_path, manager):
    scope = await manager.open(
        OpenSession("unused", "main", str(tmp_path), None, "new", True, model_override=MockLLM())
    )
    assert not RuntimePaths.from_data_dir(tmp_path).session("unused").root.exists()
    assert (await manager.list_sessions()).items == ()
    await manager.close_session("unused")
    assert not scope.is_active
    assert not RuntimePaths.from_data_dir(tmp_path).session("unused").root.exists()
    assert (await manager.list_sessions()).items == ()


@pytest.mark.asyncio
async def test_session_pages_move_both_directions_and_filter(tmp_path, manager):
    for session_id in ("a", "b", "c"):
        await _session(tmp_path, manager, session_id)
    first = await manager.list_sessions(limit=1, workspace_root=str(tmp_path))
    assert [item.session_id for item in first.items] == ["a"]
    second = await manager.list_sessions(
        limit=1, cursor=first.next_cursor, workspace_root=str(tmp_path)
    )
    assert [item.session_id for item in second.items] == ["b"]
    previous = await manager.list_sessions(
        limit=1, cursor=second.previous_cursor, workspace_root=str(tmp_path)
    )
    assert previous.items == first.items
    last = await manager.list_sessions(
        limit=1, cursor=second.next_cursor, workspace_root=str(tmp_path)
    )
    assert [item.session_id for item in last.items] == ["c"]
    assert last.next_cursor is None
    assert not (await manager.list_sessions(workspace_root="/missing")).items


@pytest.mark.asyncio
async def test_workspace_membership_discovers_core_sessions_on_browse(tmp_path):
    from XBotv2.workspaces.api.contracts import WORKSPACES

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    root = await open_runtime(paths=paths)
    try:
        manager = root.require(SESSIONS)
        workspace, _ = await root.require(WORKSPACES).create(tmp_path)
        await _session(tmp_path, manager, "existing")
    finally:
        await root.close()
    root = await open_runtime(paths=paths, core_only=True)
    try:
        await _session(tmp_path, root.require(SESSIONS), "recover")
    finally:
        await root.close()
    root = await open_runtime(paths=paths)
    try:
        page = await root.require(WORKSPACES).list_sessions(workspace.workspace_id)
        assert [session.session_id for session in page.sessions] == ["recover", "existing"]
    finally:
        await root.close()


async def test_incumbent_workspace_reads_publication_and_deletion_from_another_process(tmp_path):
    from XBotv2.workspaces.api.contracts import WORKSPACES

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    helper = """
import asyncio
import sys
from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.core.api.messages import HumanInputMessage
from XBotv2.core.api.parts import TextPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.runtime import open_runtime
from XBotv2.session.api.contracts import OpenSession, SESSIONS

async def main():
    async with asyncio.timeout(10):
        host = await open_runtime(paths=RuntimePaths.from_data_dir(sys.argv[1]), core_only=True)
        try:
            sessions = host.require(SESSIONS)
            if sys.argv[3] == "create":
                thread = await sessions.open(OpenSession("a-remote", "main", sys.argv[2], "mock", "new", True))
                await thread.require(LOOP_STATE).history.append(
                    HumanInputMessage(id="hello", parts=(TextPart(text="hello"),))
                )
            else:
                await sessions.delete_session("a-remote")
        finally:
            await host.close()

asyncio.run(main())
"""

    async def remote(action):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-c",
            helper,
            str(paths.data_dir),
            str(tmp_path),
            action,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(15):
                _, stderr = await process.communicate()
            assert process.returncode == 0, stderr.decode()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    root = await open_runtime(paths=paths)
    try:
        registry = root.require(WORKSPACES)
        workspace, _ = await registry.create(tmp_path)
        await _session(tmp_path, root.require(SESSIONS), "z-local")
        first = await registry.list_sessions(workspace.workspace_id)
        assert [session.session_id for session in first.sessions] == ["z-local"]

        await remote("create")
        second = await registry.list_sessions(workspace.workspace_id)
        assert [session.session_id for session in second.sessions] == ["a-remote", "z-local"]

        await registry.set_archived("a-remote", True)
        assert (await registry.list_archived()).archived_session_ids == ("a-remote",)
        await remote("delete")
        assert not (await registry.list_archived()).sessions
        third = await registry.list_sessions(workspace.workspace_id)
        assert [session.session_id for session in third.sessions] == ["z-local"]
        assert (await registry._workspace(workspace.workspace_id)).session_count == 1
    finally:
        await root.close()


@pytest.mark.asyncio
async def test_session_catalog_pages_past_500(tmp_path, manager):
    from XBotv2.session.api.storage import ThreadFacts

    repository = manager._repository
    facts = ThreadFacts(workspace_root=str(tmp_path))
    for index in range(550):
        identity = f"s{index:04}"
        lease = repository.claim(identity)
        try:
            await repository.stage_import(identity, "main", facts)
            await repository.publish(identity)
        finally:
            repository.release(identity, lease)
    page = await manager.list_sessions()
    while page.next_cursor:
        page = await manager.list_sessions(cursor=page.next_cursor)
    assert page.items[-1].session_id == "s0549"
    assert len(page.items) == 50
    assert (await manager.list_sessions(cursor=page.previous_cursor)).items[
        -1
    ].session_id == "s0499"
