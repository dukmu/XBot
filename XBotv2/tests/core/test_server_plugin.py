"""Server host and dumb web-carrier plugin tests."""

import asyncio
from pathlib import Path
import pytest
import pytest_asyncio
import httpx
import yaml
from fastapi import APIRouter, FastAPI
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.loader.api.contracts import PluginOverlay
from XBotv2.server.api.contracts import REGISTER_ROUTE, RouteContribution
from XBotv2.server.impl.plugin import WebServer, route_keys


def test_web_server_register_is_an_effect() -> None:
    """A mounted router is removed exactly when its disposer runs (DSH-style)."""

    app = FastAPI()
    carrier = WebServer(app)

    router = APIRouter()

    @router.get("/hmr/marker")
    async def marker() -> dict[str, bool]:
        return {"ok": True}

    def paths() -> set[str]:
        return {path for _method, path in route_keys(app)}

    assert "/hmr/marker" not in paths()
    dispose = carrier.register(router)
    assert "/hmr/marker" in paths()

    dispose()
    assert "/hmr/marker" not in paths()


@pytest.mark.asyncio
async def test_mounted_router_is_dispatched_until_its_disposer_runs() -> None:
    """Registration is an effect on real dispatch, not only on route bookkeeping."""

    app = FastAPI()
    carrier = WebServer(app)

    router = APIRouter()

    @router.get("/effect/probe")
    async def probe() -> dict[str, bool]:
        return {"ok": True}

    dispose = carrier.register(router)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.get("/effect/probe")).json() == {"ok": True}
        dispose()
        assert (await client.get("/effect/probe")).status_code == 404


def test_web_server_duplicate_path_is_rejected() -> None:
    """A second router owning the same path is a composition misconfiguration."""

    app = FastAPI()
    carrier = WebServer(app)

    first = APIRouter()

    @first.get("/dup")
    async def one() -> dict[str, str]:
        return {"who": "first"}

    carrier.register(first)

    second = APIRouter()

    @second.get("/dup")
    async def two() -> dict[str, str]:
        return {"who": "second"}

    try:
        carrier.register(second)
    except Exception:
        return
    raise AssertionError("duplicate path registration must raise")




@pytest.mark.asyncio
async def test_existing_process_state_keeps_tui_session_routes_available(tmp_path):
    from XBotv2.runtime import open_runtime
    from XBotv2.workspaces.api.contracts import WORKSPACES

    paths = RuntimePaths.from_data_dir(tmp_path / "data")
    initial = await open_runtime(paths=paths)
    try:
        workspace, _created = await initial.require(WORKSPACES).create(str(tmp_path))
    finally:
        await initial.close()
    context = await open_runtime(paths=paths)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=context.server), base_url="http://test",
        ) as client:
            assert (await client.get("/sessions")).status_code == 200
            assert (await client.get("/workspaces")).status_code == 200
        listing = await context.require(WORKSPACES).list()
        assert workspace in listing.items
    finally:
        await context.destroy()


@pytest_asyncio.fixture
async def booted_server(tmp_path: Path):
    from XBotv2.runtime import open_runtime

    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    (data_dir / "config" / "plugins.yaml").write_text(
        yaml.safe_dump(
            [
                {
                    "id": "llm",
                    "name": "llm",
                    "config": {
                        "default_provider": "default",
                        "providers": {
                            "default": {
                                "protocol": "openai",
                                "base_url": "http://test",
                                "api_key": "test",
                                "default_model": "test",
                                "models": [
                                    {
                                        "model": "test",
                                        "max_context_tokens": 4096,
                                        "max_output_tokens": 1024,
                                    },
                                ],
                            },
                        },
                    },
                },
            ],
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (data_dir / "config" / "config.yaml").write_text(
        "provider: default\ntools: []\nplugins: {}\nhooks: []\n"
        "sandbox:\n  enabled: false\n  resources: []\n",
        encoding="utf-8",
    )
    server = await open_runtime(
        paths=RuntimePaths.from_data_dir(data_dir),
        overrides=PluginOverlay.parse([{"id": "session", "config": {
            "provider_name": "default", "workspace_root": str(tmp_path), "no_plugins": True,
        }}]),
    )
    try:
        yield server
    finally:
        await server.close()


@pytest.mark.asyncio
async def test_server_composition_root_owns_sessions(booted_server) -> None:
    """Sessions is an XCore service, not hidden FastAPI carrier state."""

    app = booted_server.server
    assert booted_server.sessions is not None
    assert not hasattr(app.state, "manager")
    assert not hasattr(booted_server, "web_server")


@pytest.mark.asyncio
async def test_router_contribution_is_routed_through_xcore(booted_server) -> None:
    router = APIRouter()

    @router.get("/event-owned")
    async def event_owned() -> dict[str, bool]:
        return {"ok": True}

    dispose = await booted_server.bail(
        REGISTER_ROUTE,
        RouteContribution(owner="test", router=router),
    )
    assert callable(dispose)
    assert "/event-owned" in {path for _method, path in route_keys(booted_server.server)}
    dispose()
    assert "/event-owned" not in {path for _method, path in route_keys(booted_server.server)}


@pytest.mark.asyncio
async def test_shared_http_configuration_edits_use_the_disk_revision(booted_server) -> None:
    transport = httpx.ASGITransport(app=booted_server.server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

        async def call(name, request):
            return await client.post("/operations", json={"operation": name, "request": request})

        hello = await client.post(
            "/hello",
            json={"protocol_version": "xbot.v4", "session_id": " sample ", "thread_id": " \t"},
        )
        assert hello.status_code == 200
        assert (
            hello.json()["protocol_version"],
            hello.json()["session_id"],
            hello.json()["thread_id"],
        ) == ("xbot.v4", "sample", "main")
        catalog = (await client.get("/operations")).json()["operations"]
        assert {
            "configuration.list",
            "configuration.read",
            "configuration.outline",
            "configuration.edit_value",
            "configuration.edit_list",
            "configuration.edit_mapping",
            "configuration.validate",
            "configuration.apply",
        } <= {row["name"] for row in catalog}
        assert (await call("configuration.unavailable", {})).status_code == 404
        assert (await call("configuration.read", {"id": []})).status_code == 400
        key = {"id": "config:overlay", "scope": "global"}
        before = (await call("configuration.read", key)).json()["document"]
        draft = {
            "key": key,
            "revision": before["revision"],
            "content": (
                "plugins:\n  - id: llm\n    config:\n      default_provider: future-provider\n"
                "      api_key: '$${env:XBOT_FORMAT_ONLY_TEST}'\n"
            ),
        }
        path = Path(before["source"])
        outline = (await call("configuration.outline", {"content": draft["content"]})).json()
        assert outline.get("error") is None
        span = outline["nodes"][-1].pop("scalar")
        assert outline["nodes"][-1].pop("property")["index"] == 1
        assert outline["nodes"][-1] == {"label": "api_key", "depth": 3, "line": 4, "column": 6}
        assert draft["content"].encode()[span["start"] : span["end"]].startswith(b"'")
        assert "XBOT_FORMAT_ONLY_TEST" not in str(outline)
        edit = (
            await call(
                "configuration.edit_value",
                {
                    "content": draft["content"],
                    "index": len(outline["nodes"]) - 2,
                    "value": "next-provider",
                },
            )
        ).json()
        assert edit["content"] == draft["content"].replace("future-provider", "next-provider")
        list_edit = (
            await call(
                "configuration.edit_list",
                {
                    "content": draft["content"],
                    "index": 0,
                    "operation": "add",
                    "value": "{id: example}",
                },
            )
        ).json()
        assert list_edit["content"] == draft["content"] + "  - {id: example}\n"
        mapping_edit = (
            await call(
                "configuration.edit_mapping",
                {
                    "content": draft["content"],
                    "index": 3,
                    "operation": "add",
                    "value": "providers: {}",
                },
            )
        ).json()
        assert mapping_edit["content"] == draft["content"] + "      providers: {}\n"
        assert (await call("configuration.validate", draft)).json()["document"] == before
        assert path.read_text(encoding="utf-8") == before["content"]
        syntax = (await call("configuration.validate", {**draft, "content": "plugins: ]"})).json()
        assert syntax["error"]["code"] == "invalid_document"
        assert "line 1, column 10" in syntax["error"]["message"]
        assert path.read_text(encoding="utf-8") == before["content"]

        saved = (await call("configuration.apply", draft)).json()["document"]
        assert saved["revision"] != before["revision"]
        assert saved["content"] == path.read_text(encoding="utf-8") == draft["content"]
        assert (await call("configuration.apply", draft)).json()["error"][
            "code"
        ] == "revision_conflict"


@pytest.mark.asyncio
async def test_shared_scope_conflicts_on_duplicate_creation_and_can_resume(booted_server) -> None:
    transport = httpx.ASGITransport(app=booted_server.server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        key = {"session_id": "release-review", "thread_id": "main"}

        async def call(name, request):
            return await client.post("/operations", json={"operation": name, "request": request})

        replies = await asyncio.gather(
            call("session.scope.open", {"session_id": key["session_id"]}),
            call("session.scope.open", {**key, "thread_id": "  "}),
        )
        created, duplicate = sorted(replies, key=lambda result: result.status_code)
        assert created.status_code == 200
        assert duplicate.status_code == 409 and duplicate.json()["code"] == "scope_exists"
        scope = created.json()["scope"]
        assert scope["key"] == key and not scope["activated"]
        assert (await call("session.scope.inspect", key)).json()["scope"] == scope
        assert (await call("session.scope.activate", key)).json()["scope"]["activated"]
        resumed = await call("session.scope.open", {**key, "mode": "resume"})
        assert resumed.json()["scope"]["activated"]


@pytest.mark.asyncio
async def test_overlay_settings_before_attach_use_launch_or_stored_workspace(
    booted_server, tmp_path
):
    from XBotv2.client import XBotClient, XBotClientError
    from XBotv2.session.api.contracts import OpenSession, ThreadNotActive
    from XBotv2.session.api.storage import THREAD_REPOSITORY

    saved_workspace = tmp_path / "saved-workspace"
    saved_workspace.mkdir()
    thread = await booted_server.sessions.open(
        OpenSession("stored", "main", str(saved_workspace), "default", "new", True)
    )
    await thread.require(THREAD_REPOSITORY).ensure()
    await booted_server.sessions.close_session("stored")
    client = XBotClient(
        base_url="http://test",
        transport=httpx.ASGITransport(app=booted_server.server),
    )
    try:
        launch = await client.list_configuration("", "main", overlay_only=True)
        assert launch.resources[0].scopes == ("global", "workspace")
        saved = await client.list_configuration("stored", "main", overlay_only=True)
        assert saved.resources[0].scopes == ("global", "workspace", "session")
        missing = await client.list_configuration("absent", "main", overlay_only=True)
        assert missing.resources[0].scopes == ("global",)
        with pytest.raises(XBotClientError, match="No workspace for absent/main"):
            await client.get_configuration(
                "absent", "main", "config:overlay", scope="workspace", overlay_only=True
            )

        for identity, scope, path in (
            ("", "workspace", tmp_path / ".xbot/plugins.yaml"),
            ("stored", "workspace", saved_workspace / ".xbot/plugins.yaml"),
            ("stored", "session", tmp_path / "data/sessions/stored/config.yaml"),
        ):
            document = await client.get_configuration(
                identity, "main", "config:overlay", scope=scope, overlay_only=True
            )
            content = f"# {identity or 'launch'} / {scope}\nplugins: []\n"
            result = await client.save_configuration(
                identity,
                "main",
                document.model_copy(update={"content": content}),
                overlay_only=True,
            )
            assert result.source == str(path)
            assert path.read_text() == content
        with pytest.raises(ThreadNotActive):
            await booted_server.sessions.locate("stored", "main")
    finally:
        await client.close()


@pytest.mark.asyncio
async def test_broken_workspace_overlay_identifies_the_source_before_attach(
    booted_server, tmp_path
):
    overlay = tmp_path / ".xbot/plugins.yaml"
    overlay.parent.mkdir()
    broken = "plugins: [\n"
    overlay.write_text(broken)
    transport = httpx.ASGITransport(app=booted_server.server)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        opened = await client.post("/sessions", json={"workspace_root": str(tmp_path)})
        assert opened.status_code == 400
        error = opened.json()
        assert error["code"] == "invalid_overlay_yaml"
        assert (str(overlay) + ": Invalid YAML at line 2, column 1") in error["message"]
        reply = await client.post(
            "/operations",
            json={
                "operation": "configuration.read",
                "request": {"id": "config:overlay", "scope": "workspace"},
            },
        )
        assert reply.json()["document"]["content"] == broken
