"""Empty sessions through the production server and session owner."""

import httpx
import pytest
from XBotv2.config.api.contracts import SETTINGS
from XBotv2.config.api.protocol import OVERLAY_RESOURCE
from XBotv2.runtime import open_runtime
from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.llm.impl.mock import MockLLM
from XBotv2.persistence.api.contracts import SessionScope
from XBotv2.persistence.impl.store import Store
from XBotv2.session.api.contracts import SessionNotFound
from XBotv2.agentloop.api.storage import ARCHIVE


@pytest.mark.asyncio
async def test_empty_active_trajectory_and_delete(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    host = await open_runtime(paths=paths)
    try:
        manager = host.sessions
        await manager.open_session(
            session_id="empty",
            thread_id="main",
            provider_name="default",
            workspace_root=str(tmp_path),
            no_plugins=True,
            llm_override=MockLLM(),
        )
        thread = paths.session("empty").thread("main")
        assert not thread.root.exists()
        result = await host.require(ARCHIVE).trajectory_page("empty", "main", cursor=None, limit=10)
        assert result.page.items == ()
        assert result.page.older_cursor is None
        assert result.newest_position == 0
        assert not thread.root.exists()
        with pytest.raises(OperationError, match="anchor"):
            await host.require(ARCHIVE).trajectory_page(
                "empty", "main", cursor=None, limit=10, before=2
            )
        with pytest.raises(OperationError, match="cursor"):
            await host.require(ARCHIVE).trajectory_page("empty", "main", cursor="invalid", limit=10)
        with pytest.raises(SessionNotFound):
            await manager.thread_summary("empty", "missing")
        # An empty session may also have an allocated directory.
        paths.session("empty").root.mkdir(parents=True, exist_ok=True)
        await manager.delete_session("empty")
        assert not paths.session("empty").root.exists()
        with pytest.raises(SessionNotFound):
            await manager.delete_session("empty")
    finally:
        await host.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("save_via", ["settings", "resource", "operation", "plugin-config"])
async def test_empty_session_with_saved_configuration_can_be_resumed(tmp_path, save_via):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    host = await open_runtime(paths=paths)
    try:
        manager = host.sessions
        for session_id in ("empty", "nonempty"):
            await manager.open_session(
                session_id=session_id,
                thread_id="main",
                provider_name="default",
                workspace_root=str(tmp_path),
                no_plugins=True,
                llm_override=MockLLM(),
            )
        thread = await manager.locate("nonempty", "main")
        if save_via == "settings":
            settings = thread.require(SETTINGS)
            entry = settings.plugin_config("coretools")
            await settings.replace_plugin_config(
                "coretools",
                entry.revision,
                {"shell_max_timeout_seconds": 42},
            )
        else:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=host.server),
                base_url="http://test",
            ) as client:
                if save_via == "resource":
                    path = (
                        "/sessions/nonempty/threads/main/configuration/config:overlay?scope=session"
                    )
                    document = (await client.get(path)).json()
                    response = await client.put(path, json={**document, "content": "plugins: []\n"})
                    assert response.status_code == 200, response.text
                elif save_via == "plugin-config":
                    path = "/sessions/nonempty/threads/main/plugin-config"
                    response = await client.get(path, params={"scope": "session"})
                    assert response.status_code == 200, response.text
                    response = await client.patch(
                        f"{path}/coretools",
                        params={"scope": "session"},
                        json={
                            "revision": response.json()["revision"],
                            "config": {"shell_max_timeout_seconds": 42},
                        },
                    )
                    assert response.status_code == 200, response.text
                else:
                    key = {
                        "id": OVERLAY_RESOURCE,
                        "scope": "session",
                        "thread": {"session_id": "nonempty", "thread_id": "main"},
                    }
                    response = await client.post(
                        "/operations", json={"operation": "configuration.read", "request": key}
                    )
                    assert response.status_code == 200, response.text
                    document = response.json()["document"]
                    response = await client.post(
                        "/operations",
                        json={
                            "operation": "configuration.apply",
                            "request": {
                                "key": key,
                                "revision": document["revision"],
                                "content": "plugins: []\n",
                            },
                        },
                    )
                    assert response.status_code == 200, response.text
                    assert response.json()["document"]["content"] == "plugins: []\n"
        config = paths.session("nonempty").config_file
        saved = config.read_text(encoding="utf-8")
        await manager.close_session("empty")
        assert not paths.session("empty").root.exists()
        await manager.close_session("nonempty")
        assert config.read_text(encoding="utf-8") == saved
        await host.close()
        host = await open_runtime(paths=paths)
        manager = host.sessions
        resumed = await manager.open_session(
            session_id="nonempty",
            thread_id="main",
            mode="resume",
            provider_name="default",
            workspace_root=None,
            no_plugins=True,
            llm_override=MockLLM(),
        )
        if save_via in {"settings", "plugin-config"}:
            assert resumed.require(SETTINGS).plugin_config("coretools").overrides == {
                "shell_max_timeout_seconds": 42,
            }
        await manager.delete_session("nonempty")
        assert not config.exists()
    finally:
        await host.close()


async def test_config_save_requires_durable_identity_and_session_writer(tmp_path, monkeypatch):
    from XBotv2.session.impl.storage import ThreadRepository

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    host = await open_runtime(paths=paths)
    competitor = await open_runtime(paths=paths)
    key = {
        "id": OVERLAY_RESOURCE,
        "scope": "session",
        "thread": {"session_id": "configured", "thread_id": "main"},
    }

    async def apply(client, document, content):
        response = await client.post(
            "/operations",
            json={
                "operation": "configuration.apply",
                "request": {
                    "key": key,
                    "revision": document["revision"],
                    "content": content,
                },
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    async def fail(_thread):
        raise OperationError("busy", "Controlled storage failure before save.")

    try:
        await host.sessions.open_session(
            session_id="configured",
            thread_id="main",
            provider_name="default",
            workspace_root=str(tmp_path),
            no_plugins=True,
            llm_override=MockLLM(),
        )
        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=host.server), base_url="http://test"
            ) as client,
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=competitor.server), base_url="http://test"
            ) as other,
        ):
            before = await client.post(
                "/operations", json={"operation": "configuration.read", "request": key}
            )
            original = before.json()["document"]
            path = paths.session("configured").config_file
            with monkeypatch.context() as patch:
                patch.setattr(ThreadRepository, "ensure", fail)
                failed = await apply(client, original, "plugins: []\n")
            assert failed["error"]["code"] == "busy"
            assert not path.exists()

            saved = (await apply(client, original, "plugins: []\n"))["document"]
            changed = "plugins: []\n# edited by another runtime\n"
            competing = await apply(other, saved, changed)
            assert competing["error"]["code"] == "busy"
            assert path.read_text(encoding="utf-8") == saved["content"]

            await host.sessions.close_session("configured")
            result = (await apply(other, saved, changed))["document"]
            assert result["content"] == changed
    finally:
        await host.close()
        await competitor.close()


@pytest.mark.asyncio
async def test_delete_unmaterialized_session(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    host = await open_runtime(paths=paths)
    try:
        await host.sessions.open_session(
            session_id="empty",
            thread_id="main",
            provider_name="default",
            workspace_root=str(tmp_path),
            no_plugins=True,
            llm_override=MockLLM(),
        )
        assert not paths.session("empty").root.exists()
        await host.sessions.delete_session("empty")
        assert not paths.session("empty").root.exists()
    finally:
        await host.close()


async def test_delete_drain_failure_keeps_claim_until_process_close(tmp_path):
    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    host = await open_runtime(paths=paths)
    fail = True

    async def drain():
        if fail:
            raise RuntimeError("delete drain fault")

    try:
        thread = await host.sessions.open_session(
            session_id="owned",
            thread_id="main",
            provider_name="default",
            workspace_root=str(tmp_path),
            no_plugins=True,
            llm_override=MockLLM(),
        )
        await host.sessions.rename_session("owned", "persisted")
        thread.pre_stop(drain)
        with pytest.raises(ExceptionGroup):
            await host.sessions.delete_session("owned")
        assert (await host.sessions.session_summary("owned")).title == "persisted"
        with Store.open(paths.data_dir) as competitor:
            with pytest.raises(OperationError) as conflict:
                competitor.acquire(SessionScope("owned"))
            assert conflict.value.code == "busy"
    finally:
        fail = False
        await host.close()
    with Store.open(paths.data_dir) as competitor:
        competitor.acquire(SessionScope("owned")).release()
