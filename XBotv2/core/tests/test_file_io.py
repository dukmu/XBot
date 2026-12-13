import errno
import os

import pytest

from XBotv2.core.api import file_io


@pytest.mark.parametrize("error_code", [errno.EXDEV, errno.EOPNOTSUPP, errno.EPERM])
def test_create_text_without_links_preserves_existing_destination(tmp_path, monkeypatch, error_code):
    def unsupported_link(*args):
        raise OSError(error_code, "hard links unavailable")

    monkeypatch.setattr(os, "link", unsupported_link)
    destination = tmp_path / "new" / "agent.md"
    file_io.write_text_atomic(destination, "first", create_only=True)
    with pytest.raises(FileExistsError):
        file_io.write_text_atomic(destination, "second", create_only=True)
    assert destination.read_text(encoding="utf-8") == "first"


def test_failed_exclusive_copy_removes_its_destination(tmp_path, monkeypatch):
    staged = tmp_path / "spool"
    staged.write_bytes(b"completed input")
    destination = tmp_path / "output"

    def fail_copy(source, output):
        output.write(source.read_bytes()[:2])
        raise OSError(errno.ENOSPC, "simulated write failure")

    monkeypatch.setattr(file_io, "try_hardlink", lambda *_: False)
    monkeypatch.setattr(file_io, "copy_file_contents", fail_copy)
    with pytest.raises(OSError, match="simulated write failure"):
        file_io.publish_new_file(staged, destination)
    assert not destination.exists()
    assert staged.read_bytes() == b"completed input"
