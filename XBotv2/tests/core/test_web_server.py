"""Compiled Web server and API proxy tests."""

from pathlib import Path

import httpx
import pytest

import XBotv2.web_server as web_server


def _static_root(tmp_path: Path) -> Path:
    root = tmp_path / "web"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<main>XBot Web</main>", encoding="utf-8")
    (root / "assets" / "app.js").write_text("window.XBOT = true", encoding="utf-8")
    return root


@pytest.mark.asyncio
async def test_web_app_serves_assets_and_spa_routes(tmp_path):
    app = web_server.create_web_app(
        _static_root(tmp_path),
        api_url="http://localhost",
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        assert (await client.get("/")).text == "<main>XBot Web</main>"
        assert (
            await client.get("/sessions/current")
        ).text == "<main>XBot Web</main>"
        assert (await client.get("/assets/app.js")).text == "window.XBOT = true"


@pytest.mark.asyncio
async def test_web_app_proxies_with_one_pool_and_preserves_wire_headers(tmp_path, monkeypatch):
    requests = []
    opened = []
    closed = []

    async def upstream(request):
        requests.append(request)
        return httpx.Response(
            200, stream=httpx.ByteStream(b'data: ready\n\n'), headers=[
                ("content-type", "text/event-stream"),
                ("connection", "x-upstream"), ("x-upstream", "local"),
                ("set-cookie", "a=1"), ("set-cookie", "b=2"),
            ],
        )

    class Transport(httpx.MockTransport):
        async def aclose(self):
            closed.append(True)

    def transport(*, uds):
        opened.append(uds)
        return Transport(upstream)

    monkeypatch.setattr(web_server.httpx, "AsyncHTTPTransport", transport)
    app = web_server.create_web_app(_static_root(tmp_path), api_url="http://localhost", uds_path="/tmp/xbot.sock")
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test",
    ) as client:
        response = await client.post(
            "/api/events?tag=a&tag=b", content=b"posted",
            headers={"connection": "x-local", "x-local": "value"},
        )
        assert response.text == "data: ready\n\n"
        assert response.headers.get_list("set-cookie") == ["a=1", "b=2"]
        assert "x-upstream" not in response.headers
        client.cookies.clear()
        await client.get("/api/health")
        assert not closed

    assert opened == ["/tmp/xbot.sock"] and closed == [True]
    first, second = requests
    assert first.method == "POST" and first.url.path == "/events"
    assert first.url.params.get_list("tag") == ["a", "b"]
    assert first.content == b"posted" and "x-local" not in first.headers
    assert "cookie" not in second.headers
