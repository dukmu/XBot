"""Shared test fixtures for XBotv2 core tests.

Principles:
- No module-level state — all caches are constructor-injected.
- temp_data_dir only — never real data/sessions/.
- MockLLM for deterministic responses.
- Each test creates its own engine — no shared state.
"""

import os

import pytest


@pytest.fixture(autouse=True, scope="session")
def _local_proxy_environment():
    """Keep the ambient proxy configuration out of the suite.

    Every HTTP test here talks to a server on this machine, and ``httpx`` parses
    each ``NO_PROXY`` entry as a URL when it builds a client -- so an entry such
    as ``[::1]`` (its port parses as ``":1]"``) makes ``httpx.AsyncClient()``
    raise before a request is ever made. That is a property of the machine, not
    of the code under test.

    Only the *ambient* settings are normalised; the client's own behaviour is
    covered by ``tests/core/test_client.py``, which asserts that a loopback
    target ignores them and a remote one does not.
    """
    names = ("NO_PROXY", "no_proxy", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY",
             "https_proxy", "ALL_PROXY", "all_proxy")
    saved = {name: os.environ.pop(name, None) for name in names}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is not None:
                os.environ[name] = value


@pytest.fixture
def temp_data_dir(tmp_path):
    """Create a temporary data directory with required subdirectories."""
    data_dir = tmp_path / "data"
    (data_dir / "config").mkdir(parents=True)
    return data_dir


@pytest.fixture
def temp_workspace(tmp_path):
    """Create a temporary workspace directory."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.fixture
async def artifact_store(tmp_path):
    from XBotv2.agentloop.impl.artifacts import ArtifactStore
    from XBotv2.agentloop.impl.storage import bind_agentloop
    from XBotv2.core.api.paths import RuntimePaths
    from XBotv2.persistence.api.contracts import ThreadScope
    from XBotv2.persistence.impl.store import Store
    from XBotv2.session.api.storage import ThreadFacts
    from XBotv2.session.impl.storage import SessionRepository

    root = tmp_path / "artifact-data"
    paths = RuntimePaths.from_data_dir(root).session("test-session").thread("test-thread")
    with Store.open(root) as store:
        sessions = SessionRepository(store)
        lease = sessions.claim(paths.session_id)
        thread = sessions.bind_thread(paths.session_id, paths.thread_id)
        await thread.remember(ThreadFacts(workspace_root=str(tmp_path)))
        data = bind_agentloop(store).at(ThreadScope(paths.session_id, paths.thread_id), lease)
        yield ArtifactStore(paths, data, thread)
