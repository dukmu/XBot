"""Exercise a previous release and the installed candidate against one real data directory."""

import argparse
import asyncio
from contextlib import closing
from importlib import import_module
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import yaml

from XBotv2 import __version__
from XBotv2.agentloop.api.rollout import RolloutBatch
from XBotv2.agentloop.impl.artifacts import ArtifactStore
from XBotv2.agentloop.impl.rollout_replay import replay_requests
from XBotv2.agentloop.impl.storage import bind_agentloop
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.persistence.api.contracts import ThreadScope
from XBotv2.persistence.impl.store import Store
from XBotv2.session.impl.storage import SessionRepository, ThreadRepository
from scripts.accept_runtime import ATTACHMENT, SESSION_ID, THREAD_ID, _server, _turn
from scripts.stress.provider import NetworkMockLLM
from scripts.stress.server import _write_config


_FIRST_RELEASE_SOURCE = "e827e802d43575017d1c1f240189fa3d2fb35aa8"
_TAG = re.compile(r"v(\d+)\.(\d+)\.(\d+)\Z")


def _previous_ref() -> str:
    target = tuple(map(int, __version__.split(".")))
    tags = subprocess.check_output(["git", "tag", "--merged", "HEAD", "--list", "v*"], text=True)
    candidates = []
    for tag in tags.splitlines():
        if match := _TAG.fullmatch(tag):
            version = tuple(map(int, match.groups()))
            if version < target:
                candidates.append((version, tag))
    if candidates:
        return max(candidates)[1]
    if target == (0, 0, 1):
        return _FIRST_RELEASE_SOURCE
    release = import_module(f"XBotv2.migrations.v{'_'.join(map(str, target))}")
    if fallback := getattr(release, "PREVIOUS_SOURCE", None):
        return fallback
    raise RuntimeError(f"No previous stable tag is reachable for XBot {__version__}")


def _previous_executable(root: Path, ref: str) -> Path:
    source = root / "previous"
    source.mkdir()
    archive = subprocess.check_output([
        "git", "archive", ref, "XBotv2", "XCore", "pyproject.toml", "uv.lock",
    ])
    subprocess.run(["tar", "-xf", "-", "-C", str(source)], input=archive, check=True)
    subprocess.run(
        ["uv", "sync", "--locked", "--no-dev", "--python", sys.executable],
        cwd=source, check=True,
    )
    return source / ".venv" / "bin" / "xbot"


async def verify(root: Path, previous_executable: Path | None = None) -> None:
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError(f"Upgrade fixture directory must be empty: {root}")
    ref = _previous_ref()
    previous = previous_executable or _previous_executable(root, ref)
    candidate = Path(sys.executable).with_name("xbot")
    workspace = root / "workspace"
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    original_source = "original workspace file\n"
    (workspace / "source.txt").write_text(original_source, encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "source.txt"], check=True)
    subprocess.run([
        "git", "-C", str(workspace), "-c", "user.name=XBot CI", "-c", "user.email=ci@example.invalid",
        "commit", "-qm", "Set up the migration fixture",
    ], check=True)
    project_config = workspace / ".xbot" / "plugins.yaml"
    project_config.parent.mkdir()
    sandbox = {"enabled": True}
    if ref == _FIRST_RELEASE_SOURCE:
        sandbox["workspace_write"] = "allow"
    project_config.write_text(
        yaml.safe_dump([{"id": "sandbox", "config": sandbox}]), encoding="utf-8",
    )
    data = root / "data"
    rollout = data / "sessions" / SESSION_ID / "threads" / THREAD_ID / "rollout.jsonl"
    global_config = data / "config" / "plugins.yaml"
    paths = (global_config, project_config)

    async with NetworkMockLLM(
        mock_tools=True, chunk_delay_ms=5,
        shell_command="cat source.txt > generated.txt && cat generated.txt",
    ) as provider:
        _write_config(data, provider.base_url)
        async with _server(root, previous, "previous") as (client, _):
            opened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID,
                workspace_root=str(workspace),
            )).data
            history, _ = await _turn(client, cursor=opened.event_cursor, number=1)
            assert (workspace / "generated.txt").read_text() == original_source
            human = next(item for item in history if item.kind == "human_input")
            attachment = human.artifacts[0].id
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT

        originals = {path: path.read_bytes() for path in (*paths, rollout)}
        with closing(sqlite3.connect(data / "storage" / "state.sqlite3")) as connection:
            marker = connection.execute("PRAGMA user_version").fetchone()
        provider.shell_command = "cat source.txt >> generated.txt && cat generated.txt"
        async with _server(root, candidate, "upgrade") as (client, _):
            opened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume",
            )).data
            assert opened.history.items == history
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
            [backup] = (data / "migration-backups").iterdir()
            with closing(sqlite3.connect(backup / "state.sqlite3")) as snapshot:
                assert snapshot.execute("PRAGMA user_version").fetchone() == marker
                assert snapshot.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            for path, original in originals.items():
                if path.read_bytes() != original:
                    assert (backup / "files" / path.relative_to(path.anchor)).read_bytes() == original
            thread = RuntimePaths.from_data_dir(data).session(SESSION_ID).thread(THREAD_ID)
            with rollout.open("rb") as stream, Store.open(data, "read_only") as store:
                repository = bind_agentloop(store).at(ThreadScope(SESSION_ID, THREAD_ID))
                thread_store = ThreadRepository(SessionRepository(store), SESSION_ID, THREAD_ID)
                artifacts = ArtifactStore(thread, repository, thread_store)
                events = (event for line in stream for event in RolloutBatch.model_validate_json(line).events)
                requests = list(replay_requests(events, artifacts=artifacts))
            assert len(requests) == 2
            assert all(request.messages and request.tools for _, request in requests)
            assert any("acceptance input 1" in message.model_dump_json() for message in requests[0][1].messages)
            final, _ = await _turn(client, cursor=opened.event_cursor, number=2)
            assert final[:len(history)] == history
            assert (workspace / "generated.txt").read_text() == original_source * 2
            assert (workspace / "source.txt").read_text() == original_source

        async with _server(root, candidate, "reopened") as (client, _):
            reopened = (await client.open_session(
                session_id=SESSION_ID, thread_id=THREAD_ID, mode="resume",
            )).data
            assert reopened.history.items == final
            assert list((data / "migration-backups").iterdir()) == [backup]
            assert await client.read_artifact(SESSION_ID, THREAD_ID, attachment) == ATTACHMENT
    print("Upgrade preserved the Git workspace, model requests, streamed history, attachment, and backups across restart.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--previous-executable", type=Path)
    options = parser.parse_args()
    previous = options.previous_executable.resolve() if options.previous_executable else None
    asyncio.run(verify(options.root.resolve(), previous))
