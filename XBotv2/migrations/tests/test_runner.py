from contextlib import closing
from types import SimpleNamespace

import pytest

from XBotv2.core.api.errors import OperationError
from XBotv2.core.api.paths import RuntimePaths
from XBotv2.migrations import runner
from XBotv2.persistence.impl import database


@pytest.fixture
def installation(tmp_path, monkeypatch):
    paths = RuntimePaths.from_data_dir(tmp_path)
    state = tmp_path / database.DATABASE
    database.initialize(tmp_path, state, version=10)
    config = tmp_path / "settings.yaml"
    config.write_bytes(b"original\n")

    def upgrade_first(connection, _paths, _workspace, update):
        connection.execute("CREATE TABLE example(value INTEGER)")
        connection.execute("INSERT INTO example VALUES (1)")
        update(config, lambda raw: raw + b"first upgrade\n")

    def upgrade_second(connection, _paths, _workspace, update):
        connection.execute("INSERT INTO example VALUES (2)")
        update(config, lambda raw: raw + b"second upgrade\n")

    first = SimpleNamespace(RELEASE="1.0.0", STORAGE_FROM=10, STORAGE_TO=11, upgrade=upgrade_first)
    second = SimpleNamespace(RELEASE="1.1.0", STORAGE_FROM=11, STORAGE_TO=12, upgrade=upgrade_second)
    monkeypatch.setattr(runner, "_RELEASES", (first, second))
    monkeypatch.setattr(database, "FORMAT_VERSION", second.STORAGE_TO)
    return paths, state, config, second


def test_pending_steps_run_in_order_once_with_one_original_backup(installation):
    paths, state, config, _ = installation
    for _ in range(2):
        runner.migrate_startup(paths, "1.1.0")

    assert config.read_bytes() == b"original\nfirst upgrade\nsecond upgrade\n"
    with closing(database.connect(state, "ro")) as connection:
        assert database.format_version(connection) == 12
        assert connection.execute("SELECT value FROM example ORDER BY value").fetchall() == [(1,), (2,)]
    [backup] = (paths.data_dir / "migration-backups").iterdir()
    assert (backup / "files" / config.relative_to(config.anchor)).read_bytes() == b"original\n"
    with closing(database.connect(backup / "state.sqlite3", "ro")) as connection:
        assert database.format_version(connection) == 10
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_failure_in_the_second_step_restores_first_step_writes(installation):
    paths, state, config, second = installation
    upgrade = second.upgrade

    def fail(*args):
        upgrade(*args)
        raise RuntimeError("simulated migration failure")

    second.upgrade = fail
    with pytest.raises(RuntimeError, match="simulated migration failure"):
        runner.migrate_startup(paths, "1.1.0")
    assert config.read_bytes() == b"original\n"
    with closing(database.connect(state, "ro")) as connection:
        assert database.format_version(connection) == 10
        assert connection.execute("SELECT name FROM sqlite_schema WHERE name = 'example'").fetchone() is None
    second.upgrade = upgrade
    runner.migrate_startup(paths, "1.1.0")
    assert config.read_bytes().endswith(b"second upgrade\n")


def test_a_newer_marker_changes_neither_database_nor_configuration(installation):
    paths, state, config, _ = installation
    with closing(database.connect(state, "rw")) as connection:
        connection.execute("PRAGMA user_version = 99")
    with pytest.raises(OperationError, match="No XBot release migration"):
        runner.migrate_startup(paths, "1.1.0")
    with closing(database.connect(state, "ro")) as connection:
        assert database.format_version(connection) == 99
    assert config.read_bytes() == b"original\n"
    assert not (paths.data_dir / "migration-backups").exists()


def test_failure_restores_a_streamed_rollout_before_retry(installation):
    paths, state, _, second = installation
    rollout = paths.data_dir / "rollout.jsonl"
    rollout.write_bytes(b'previous-session-record\n')
    upgrade = second.upgrade
    first = runner._RELEASES[0]
    first_upgrade = first.upgrade

    def first_rewrite(connection, paths, workspace, backups):
        first_upgrade(connection, paths, workspace, backups)

        def convert(staged):
            staged.write_bytes(b"intermediate-session-record\n")
            return True

        backups.rewrite(rollout, convert)

    first.upgrade = first_rewrite

    def replace_rollout(_connection, _paths, _workspace, backups):
        assert rollout.read_bytes() == b"intermediate-session-record\n"
        def convert(staged):
            staged.write_bytes(b'upgraded-session-record\n')
            return True

        backups.rewrite(rollout, convert)
        raise RuntimeError("simulated failure after rollout publication")

    second.upgrade = replace_rollout
    with pytest.raises(RuntimeError, match="after rollout publication"):
        runner.migrate_startup(paths, "1.1.0")

    assert rollout.read_bytes() == b'previous-session-record\n'
    with closing(database.connect(state, "ro")) as connection:
        assert database.format_version(connection) == 10
    [backup] = (paths.data_dir / "migration-backups").iterdir()
    assert (backup / "files" / rollout.relative_to(rollout.anchor)).read_bytes() == rollout.read_bytes()

    second.upgrade = upgrade
    runner.migrate_startup(paths, "1.1.0")


def test_cyclic_upgrade_path_stops_before_creating_backups(installation):
    paths, state, config, second = installation
    second.STORAGE_TO = 10
    with pytest.raises(OperationError, match="No XBot release migration"):
        runner.migrate_startup(paths, "1.1.0")
    assert not (paths.data_dir / "migration-backups").exists()
    assert config.read_bytes() == b"original\n"
    with closing(database.connect(state, "ro")) as connection:
        assert database.format_version(connection) == 10
