"""Media references remain complete across authorization, fork, and exchange."""

from contextlib import aclosing
import errno
import os
from zipfile import ZipFile

import pytest

from XBotv2.agentloop.api.state import LOOP_STATE
from XBotv2.agentloop.api.storage import ARCHIVE
from XBotv2.agentloop.impl import exchange
from XBotv2.core.api.artifacts import ArtifactKind
from XBotv2.core.api.domain import ToolCallId, ToolTiming
from XBotv2.core.api.messages import ToolMessage
from XBotv2.core.api.parts import MediaPart
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.core.api.tools import ToolCallRef, ToolOutput, ToolSucceeded
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.session.api.contracts import SESSIONS
from XBotv2.tests.runtime import thread_scope


@pytest.mark.parametrize("hardlinks", [True, False])
async def test_tool_media_authorization_fork_resume_and_exchange(tmp_path, monkeypatch, hardlinks):
    if not hardlinks:
        def unsupported_link(*args):
            raise OSError(errno.EOPNOTSUPP, "hard links unavailable")

        monkeypatch.setattr(os, "link", unsupported_link)
    paths = RuntimePaths.from_data_dir(tmp_path / "data")

    async def opened(mode):
        return await thread_scope(
            paths=paths,
            session_id="media",
            mode=mode,
            llm_override=MockLLM([{"content": "done"}]),
            extra_plugins=[{"id": "caption", "config": {"auto": False}}],
        )

    async def assert_artifact(archive, session, ref):
        payload = await archive.artifact(session, "main", ref.id)
        async with aclosing(payload.content):
            assert b"".join([chunk async for chunk in payload.content]) == b"media bytes"

    scope = await opened("new")
    try:
        async with scope.artifacts.spool_file() as spool:
            spool.write_bytes(b"media bytes")
            source = spool.stat()
            ref = await scope.artifacts.adopt_file(
                ArtifactKind.MEDIA, spool, media_type="image/png", name="named.png"
            )
            assert os.path.samestat(source, paths.session("media").thread("main").artifact_file(ref.id).stat())
        alias = await scope.artifacts.put(
            ArtifactKind.ATTACHMENT, b"media bytes", name="same-content.bin",
        )
        message = ToolMessage(
            id="media-tool",
            call=ToolCallRef(id=ToolCallId("call"), name="read"),
            outcome=ToolSucceeded(output=ToolOutput(parts=(MediaPart(artifact=ref),))),
            timing=ToolTiming(duration_ms=1),
        )
        await scope.require(LOOP_STATE).history.append(message)
        archive = scope.root.require(ARCHIVE)
        await assert_artifact(archive, "media", ref)
        count, stats = await archive.surface_stats("media", "main")
        assert count == 1 and stats.tool_ms == 1
        fork = await scope.root.require(SESSIONS).fork_session("media")
        package = tmp_path / "media.jsonl"
        await archive.export_rollout("media", "main", package)
        with pytest.raises(FileExistsError):
            await archive.export_rollout("media", "main", package)
        oversized = tmp_path / "oversized.zip"
        with monkeypatch.context() as patch:
            patch.setattr(exchange, "_MANIFEST_BYTES", 1)
            with pytest.raises(ValueError, match="manifest is too large"):
                await archive.export_rollout("media", "main", oversized)
        assert not oversized.exists()
        standalone = tmp_path / "attachment.png"
        await scope.artifacts.export_file(ref, standalone)
        assert standalone.read_bytes() == b"media bytes"
        opened_members = []
        original_open = ZipFile.open

        def count_members(self, name, *args, **kwargs):
            if isinstance(name, str) and name.startswith("objects/"):
                opened_members.append(name)
            return original_open(self, name, *args, **kwargs)

        with monkeypatch.context() as patch:
            patch.setattr(ZipFile, "open", count_members)
            imported = await archive.import_rollout(package)
        assert opened_members == [f"objects/{ref.sha256}"]
        for session in (fork, imported):
            await assert_artifact(archive, session, ref)
            await assert_artifact(archive, session, alias)
            assert await archive.message(session, "main", "media-tool") == message
            assert await archive.surface_stats(session, "main") == (count, stats)
            assert await archive.session_has_messages(session)
    finally:
        await scope.root.close()
    resumed = await opened("resume")
    try:
        archive = resumed.root.require(ARCHIVE)
        await assert_artifact(archive, "media", ref)
        assert await archive.message("media", "main", "media-tool") == message
        await resumed.root.require(SESSIONS).delete_session("media")
        assert not paths.session("media").root.exists()
        assert not resumed.root.require(SESSIONS).session_exists("media")
        await assert_artifact(archive, fork, ref)
    finally:
        await resumed.root.close()


async def test_staging_reaper_respects_another_runtime_writer(tmp_path):
    from XBotv2.runtime import open_runtime
    from XBotv2.session.api.storage import ThreadFacts

    paths = RuntimePaths(tmp_path / "data", settings_root=tmp_path / "settings")
    staging = paths.session("staged")
    producer = await open_runtime(paths=paths, core_only=True)
    consumer = await open_runtime(paths=paths, core_only=True)
    try:
        repository = producer.require(SESSIONS)._repository
        lease = repository.claim("staged")
        try:
            await repository.stage_import(
                "staged", "main", ThreadFacts(workspace_root=str(tmp_path))
            )
            objects = staging.thread("main").artifacts_dir
            objects.mkdir(parents=True)
            (objects / "partial").write_text("temporary")
            staging.config_file.parent.mkdir(parents=True)
            staging.config_file.write_text("{}")
            sessions = consumer.require(SESSIONS)
            assert not sessions.session_exists("staged")
            await sessions._reap_unpublished()
            assert objects.exists()
            assert staging.config_file.exists()
        finally:
            repository.release("staged", lease)

        await sessions._reap_unpublished()
        assert not staging.root.exists()
        assert not staging.config_file.exists()
        assert not await repository.unpublished("")
    finally:
        await consumer.close()
        await producer.close()
