"""Behavioral tests for the core filesystem XBotv2.tools."""

from __future__ import annotations

import base64
from hashlib import sha256
from pathlib import Path
import json
import pytest
from XBotv2.coretools.impl import filesystem as filesystem_module
from XBotv2.coretools.impl.filesystem import edit, path as manage_path, read, search
from XBotv2.coretools.api.filesystem import resolve_operation
from XBotv2.tests.runtime import sandbox_executor
from XBotv2.core.api import filesystem_worker as filesystem_operations
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.tools import ToolFailed, ToolOutcome, ToolSucceeded


def _success(result: ToolOutcome) -> ToolSucceeded:
    assert isinstance(result, ToolSucceeded)
    return result


def _failure(result: ToolOutcome) -> ToolFailed:
    assert isinstance(result, ToolFailed)
    return result


def _text(result: ToolOutcome) -> str:
    return "".join(
        part.text for part in _success(result).output.parts
        if isinstance(part, TextPart)
    )


def _images(result: ToolOutcome):
    return tuple(
        part.artifact for part in _success(result).output.parts
        if isinstance(part, MediaPart)
    )


# Test-call adapters keep each assertion focused while exercising only the
# four public merged tools.
async def read_file(path: str, **kwargs):
    return await read(path, **kwargs)


async def stat_path(path: str, **kwargs):
    return await read(path, mode="stat", **kwargs)


async def list_files(path: str, **kwargs):
    return await read(path, mode="list", **kwargs)


async def write_file(path: str, content: str, **kwargs):
    return await edit(path, mode="write", content=content, **kwargs)


async def edit_file(path: str, old_text: str, new_text: str, **kwargs):
    return await edit(
        path, mode="replace", old_text=old_text, new_text=new_text, **kwargs
    )


async def patch_file(path: str, patch: str, **kwargs):
    return await edit(path, mode="patch", patch=patch, **kwargs)


async def make_directory(path: str, **kwargs):
    return await manage_path(operation="mkdir", path=path, **kwargs)


async def copy_path(source: str, destination: str, **kwargs):
    return await manage_path(
        operation="copy", source=source, destination=destination, **kwargs
    )


async def move_path(source: str, destination: str, **kwargs):
    return await manage_path(
        operation="move", source=source, destination=destination, **kwargs
    )


async def delete_path(path: str, **kwargs):
    return await manage_path(operation="delete", path=path, **kwargs)


def test_native_edit_preserves_crlf_and_write_replaces_final_symlinks(tmp_path):
    target = tmp_path / "notes.txt"
    before, after = b"one\r\nold\r\nlast", b"one\r\nnew\r\nlast"
    target.write_bytes(before)
    result = filesystem_operations.execute(
        "edit",
        {
            "path": str(target),
            "old_text": "old",
            "new_text": "new",
        },
    )
    assert result["ok"] and target.read_bytes() == after
    assert result["replacements"] == 1

    alias = tmp_path / "alias.txt"
    alias.symlink_to(target)
    result = filesystem_operations.execute(
        "write",
        {
            "path": str(alias),
            "content": "new regular file\n",
        },
    )
    assert result["ok"]
    assert alias.read_bytes() == b"new regular file\n"
    assert target.read_bytes() == after


def test_versioned_read_keeps_one_open_file_when_path_is_replaced(tmp_path, monkeypatch):
    target = tmp_path / "notes.txt"
    replacement = tmp_path / "replacement.txt"
    original = "旧版\r\n".encode() * 4096
    target.write_bytes(original)
    replacement.write_text("new version\n")
    image_header = filesystem_operations._image_header

    def replace_after_header(handle):
        result = image_header(handle)
        replacement.replace(target)
        return result

    monkeypatch.setattr(filesystem_operations, "_image_header", replace_after_header)
    result = filesystem_operations.execute(
        "read", {"path": str(target), "limit": 1, "capture_version": True},
    )
    assert result["ok"]
    assert result["content"] == "旧版\r\n"
    assert result["line_count"] == 4096
    assert result["sha256"] == sha256(original).hexdigest()


def test_read_keeps_universal_line_endings_and_character_cursors_across_blocks(tmp_path, monkeypatch):
    target = tmp_path / "mixed.txt"
    original = ("abc\r\n" + "λ" * 1000 + "\r" + "end").encode()
    target.write_bytes(original)
    monkeypatch.setattr(filesystem_operations, "_TEXT_CHUNK_CHARS", 4)

    first = filesystem_operations.execute("read", {
        "path": str(target), "offset": 1, "char_offset": 997, "max_chars": 2,
        "capture_version": True,
    })
    assert first["ok"] and first["content"] == "λλ"
    assert (first["next_offset"], first["next_char_offset"]) == (1, 999)
    assert first["line_count"] == 3 and first["sha256"] == sha256(original).hexdigest()

    last = filesystem_operations.execute("read", {
        "path": str(target), "offset": 1, "char_offset": 999, "max_chars": 5,
    })
    assert last["ok"] and last["content"] == "λ\rend"
    assert last["line_count"] == 3 and not last["truncated_after"]


@pytest.mark.parametrize(("data", "is_text"), [
    ("原始记录\r\n".encode() * 4096, True),
    (b"\xff" + b"x" * (2 * 1024 * 1024), False),
])
def test_versioned_stat_uses_one_file_for_text_detection_and_digest(
    tmp_path, monkeypatch, data, is_text
):
    target = tmp_path / "record"
    target.write_bytes(data)
    file_open = Path.open
    opened = []

    def count_open(path, *args, **kwargs):
        opened.append(path)
        return file_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_open)
    result = filesystem_operations.execute("stat", {"path": str(target), "capture_version": True})
    assert opened == [target]
    assert result["ok"]
    assert result["is_text"] is is_text
    assert result["sha256"] == sha256(data).hexdigest()


async def test_binary_mode_reports_metadata_without_loading_full_bytes(tmp_path, monkeypatch):
    target = tmp_path / "binary.dat"
    target.write_bytes(b"\0" * 2048)

    def unexpected_read(_path):
        raise AssertionError("binary metadata should not load the full file")

    monkeypatch.setattr(Path, "read_bytes", unexpected_read)
    result = await read(str(target), mode="binary")

    assert "2048 bytes" in _text(result)
    assert "sha256" not in _text(result)


async def search_text(pattern: str, path: str, **kwargs):
    return await search(pattern, path, mode="content", **kwargs)


async def find_files(pattern: str, path: str, **kwargs):
    return await search(pattern, path, mode="name", **kwargs)


class TestReadImage:
    @pytest.mark.asyncio
    async def test_read_image_path_returns_image_part(self, tmp_path, artifact_store):
        payload = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mP8/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
        )
        path = tmp_path / "image.png"
        path.write_bytes(payload)

        executor = sandbox_executor(workspace_root=tmp_path, enabled=False)
        artifacts = artifact_store
        result = await read(
            path=str(path), mode="media", sandbox=executor, artifacts=artifacts
        )

        assert len(_images(result)) == 1
        image = _images(result)[0]
        assert image.media_type == "image/png"
        assert (await artifacts.read(image.id)) == payload

    @pytest.mark.asyncio
    async def test_read_image_accepts_base64_and_data_url(self, tmp_path, artifact_store):
        payload = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mP8/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
        )
        encoded = base64.b64encode(payload).decode("ascii")

        executor = sandbox_executor(workspace_root=tmp_path, enabled=False)
        artifacts = artifact_store
        raw = await read(
            path="", mode="media", data=encoded,
            sandbox=executor, artifacts=artifacts,
        )
        data_url = await read(
            path="",
            mode="media",
            data=f"data:image/png;base64,{encoded}",
            sandbox=executor,
            artifacts=artifacts,
        )

        assert _images(raw)[0].media_type == "image/png"
        assert _images(data_url)[0].size == len(payload)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("allowed_redirect", (False, True))
    async def test_read_image_url_authorizes_redirects(self, monkeypatch, artifact_store, allowed_redirect):
        import httpx

        payload = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwC"
            "AAAAC0lEQVR42mP8/x8AAusB9Y9ZQmcAAAAASUVORK5CYII="
        )
        initial = "https://example.com/cat.png"
        redirected = "https://images.example.com/cat.png"
        checked = []
        served = []

        def serve(request):
            url = str(request.url)
            served.append(url)
            if url == initial:
                return httpx.Response(302, headers={"location": redirected})
            assert url == redirected
            return httpx.Response(200, headers={"content-type": "image/png"}, content=payload)

        client_type = httpx.AsyncClient
        monkeypatch.setattr(filesystem_module.httpx, "AsyncClient", lambda **kwargs: client_type(
            transport=httpx.MockTransport(serve), **kwargs
        ))

        async def authorize(url):
            checked.append(url)
            if url == redirected and not allowed_redirect:
                return "Redirect forbidden by the thread's network policy"
            return None

        result = await read(
            path="", mode="media", url=initial, artifacts=artifact_store, authorize_media_url=authorize,
        )

        assert checked == [initial, redirected]
        if allowed_redirect:
            assert served == [initial, redirected]
            assert _images(result)[0].media_type == "image/png"
        else:
            assert served == [initial]
            assert _failure(result).error.code == "network_disabled"

    @pytest.mark.asyncio
    async def test_read_image_rejects_unsupported_content(self, tmp_path):
        executor = sandbox_executor(workspace_root=tmp_path, enabled=False)
        result = await read(
            path="",
            mode="media",
            data="bm90IGFuIGltYWdl",
            sandbox=executor,
        )

        assert _failure(result).error.code == "unsupported_content"


class TestFilesystemRead:
    @pytest.mark.asyncio
    async def test_default_read_lists_directory_with_the_list_bounds(self, tmp_path):
        (tmp_path / "first.txt").write_text("first", encoding="utf-8")
        (tmp_path / "second.txt").write_text("second", encoding="utf-8")
        (tmp_path / ".hidden").write_text("hidden", encoding="utf-8")

        listing = await read_file(str(tmp_path), include_hidden=False, max_entries=1)
        expected = await read(str(tmp_path), mode="list", include_hidden=False, max_entries=1)
        assert _text(listing) == _text(expected)
        assert json.loads(_text(listing))["truncated"] is True

        utf8 = await read(str(tmp_path), mode="utf8")
        assert _failure(utf8).error.code == "not_a_file"

    @pytest.mark.asyncio
    async def test_reads_bounded_lines_with_optional_numbers(self, tmp_path):
        path = tmp_path / "sample.txt"
        path.write_text("a\nb\nc\nd\n", encoding="utf-8")

        result = await read_file(
            str(path), offset=1, limit=2, line_numbers=True
        )

        assert _text(result) == "2: b\n3: c\n\n[read truncated; continue with offset=3 and char_offset=0]"

    @pytest.mark.asyncio
    async def test_long_single_line_can_be_resumed_by_character(self, tmp_path):
        path = tmp_path / "single-line.json"
        path.write_text("x" * 100, encoding="utf-8")

        first = await read_file(str(path), max_chars=30)
        second = await read_file(str(path), offset=0, char_offset=30, max_chars=30)

        assert _text(first) == "x" * 30 + "\n[read truncated; continue with offset=0 and char_offset=30]"
        assert _text(second) == "x" * 30 + "\n[read truncated; continue with offset=0 and char_offset=60]"

    @pytest.mark.asyncio
    async def test_non_text_file_returns_metadata_and_image_dimensions(self, tmp_path):
        path = tmp_path / "pixel.png"
        path.write_bytes(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
            + (2).to_bytes(4, "big") + (3).to_bytes(4, "big")
            + b"\x00" * 8
        )

        result = await read_file(str(path))

        assert "Non-text file" in _text(result)

    @pytest.mark.asyncio
    async def test_non_text_read_does_not_attach_image_content(self, tmp_path):
        path = tmp_path / "pixel.png"
        path.write_bytes(
            b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
            + (2).to_bytes(4, "big") + (3).to_bytes(4, "big")
            + b"\x00" * 8
        )

        executor = sandbox_executor(workspace_root=tmp_path, enabled=False)
        result = await read_file(str(path), sandbox=executor)

        assert _images(result) == ()

    @pytest.mark.asyncio
    async def test_utf8_decodable_binary_returns_metadata_instead_of_controls(self, tmp_path):
        path = tmp_path / "controls.bin"
        path.write_bytes(b"header\x00payload")

        result = await read_file(str(path))

        assert "\x00" not in _text(result)

    @pytest.mark.asyncio
    async def test_image_magic_overrides_an_uninformative_extension(self, tmp_path):
        path = tmp_path / "photo.bin"
        path.write_bytes(
            b"\xff\xd8\xff\xff\xc0\x00\x0b\x08\x00\x03\x00\x02" + b"\x00" * 6
        )

        result = await stat_path(str(path))
        data = json.loads(_text(result))

        assert data["is_text"] is False
        assert data["media_type"] == "image/jpeg"
        assert data["image"] == {"format": "JPEG", "width": 2, "height": 3}

    @pytest.mark.asyncio
    async def test_stat_reports_symlink_without_following_it(self, tmp_path):
        target = tmp_path / "target.txt"
        target.write_text("target", encoding="utf-8")
        link = tmp_path / "link.txt"
        link.symlink_to(target.name)

        result = await stat_path(str(link))
        data = json.loads(_text(result))

        assert data["kind"] == "symlink"
        assert data["target"] == target.name

    @pytest.mark.asyncio
    async def test_list_is_bounded_and_marks_symlinks(self, tmp_path):
        (tmp_path / "dir").mkdir()
        (tmp_path / "file.txt").write_text("hello", encoding="utf-8")
        (tmp_path / "link").symlink_to("file.txt")

        complete = await list_files(str(tmp_path))
        bounded = await list_files(str(tmp_path), max_entries=2)
        complete_data = json.loads(_text(complete))
        bounded_data = json.loads(_text(bounded))

        kinds = {entry["name"]: entry["kind"] for entry in complete_data["entries"]}
        assert kinds["link"] == "symlink"
        assert bounded_data["returned_entries"] == 2
        assert bounded_data["truncated"] is True

    @pytest.mark.asyncio
    async def test_find_skips_generated_directories_and_stops_at_limit(self, tmp_path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "app.py").write_text("pass", encoding="utf-8")
        (tmp_path / "node_modules").mkdir()
        (tmp_path / "node_modules" / "ignored.py").write_text("pass", encoding="utf-8")
        (tmp_path / "other.py").write_text("pass", encoding="utf-8")

        bounded = await find_files("*.py", str(tmp_path), max_results=1)
        complete = await find_files("*.py", str(tmp_path), max_results=10)
        bounded_data = json.loads(_text(bounded))
        complete_data = json.loads(_text(complete))

        assert bounded_data["truncated"] is True
        assert set(complete_data["files"]) == {"other.py", "src/app.py"}

    @pytest.mark.asyncio
    async def test_search_returns_structured_locations_and_clips_lines(self, tmp_path):
        (tmp_path / "a.txt").write_text("prefix ALPHA " + "x" * 30, encoding="utf-8")
        (tmp_path / "binary.dat").write_bytes(b"\xffalpha")

        result = await search_text(
            "alpha",
            str(tmp_path),
            literal=True,
            case_sensitive=False,
            max_line_chars=12,
        )
        data = json.loads(_text(result))

        assert data["returned_matches"] == 1
        match = data["matches"][0]
        assert match["path"] == "a.txt"
        assert match["line"] == 1
        assert match["column"] == 8
        assert match["text_truncated"] is True

    @pytest.mark.asyncio
    async def test_search_accepts_one_file(self, tmp_path):
        path = tmp_path / "a.txt"
        path.write_text("alpha\nbeta alpha\n", encoding="utf-8")

        result = await search_text("alpha", str(path), literal=True)
        data = json.loads(_text(result))

        assert data["kind"] == "file"
        assert data["returned_matches"] == 2
        assert data["matches"][0]["path"] == str(path)
        assert data["matches"][1]["line"] == 2


class TestFilesystemMutation:
    async def test_edit_infers_the_operation_from_deepseek_arguments(self, tmp_path):
        policy = sandbox_executor(workspace_root=tmp_path, enabled=False)
        args = {"path": "code.py", "content": "original\n"}
        assert resolve_operation("edit", args) == "write"
        _success(await edit(**args, sandbox=policy))
        patch = "--- a/code.py\n+++ b/code.py\n@@ -1 +1 @@\n-original\n+updated\n"
        assert resolve_operation("edit", {"patch": patch}) == "patch"
        _success(await edit("code.py", patch=patch, sandbox=policy))
        _success(await edit("code.py", old_text="updated", new_text="final", sandbox=policy))
        result = await edit("code.py", content="", patch=patch, sandbox=policy)
        assert _failure(result).error.code == "invalid_arguments"
        assert (tmp_path / "code.py").read_text() == "final\n"

    @pytest.mark.asyncio
    async def test_runtime_guards_files_read_before_mutation(self, tmp_path):
        import inspect

        path = tmp_path / "code.py"
        path.write_text("value = 1\n", encoding="utf-8")
        policy = sandbox_executor(workspace_root=tmp_path, enabled=False)

        assert "expected_sha256" not in inspect.signature(edit).parameters
        await read_file("code.py", sandbox=policy)
        path.write_text("value = external\n", encoding="utf-8")
        metadata = await stat_path("code.py", sandbox=policy)
        assert json.loads(_text(metadata))["changed_since_last_observation"] is True

        rejected = await write_file(
            "code.py", "value = agent\n", sandbox=policy
        )
        assert _failure(rejected).error.code == "content_changed"
        reread = await read_file("code.py", sandbox=policy, line_numbers=True)
        updated = await write_file(
            "code.py", "value = agent\n", sandbox=policy
        )
        assert _text(reread).startswith("File changed since the previous read.")
        assert _text(reread).splitlines()[1:] == ["1: value = external"]
        assert not any("sha256" in key for key in json.loads(_text(updated)))
        assert path.read_text(encoding="utf-8") == "value = agent\n"

    @pytest.mark.parametrize("method", ["replace", "patch"])
    async def test_local_edits_preserve_unrelated_changes_after_a_read(self, tmp_path, method):
        target = tmp_path / "notes.txt"
        target.write_text("old\nother\n")
        policy = sandbox_executor(workspace_root=tmp_path, enabled=False)
        _success(await read_file("notes.txt", sandbox=policy))
        target.write_text("old\nexternal change\n")

        if method == "replace":
            result = await edit_file("notes.txt", "old", "new", sandbox=policy)
        else:
            result = await patch_file(
                "notes.txt", "--- a/notes.txt\n+++ b/notes.txt\n@@ -1 +1 @@\n-old\n+new\n",
                sandbox=policy,
            )

        assert json.loads(_text(result))["changed_since_last_observation"] is True
        assert target.read_text() == "new\nexternal change\n"
        rejected = await write_file("notes.txt", "stale overwrite\n", sandbox=policy)
        assert _failure(rejected).error.code == "content_changed"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["delete", "move"])
    async def test_can_write_after_its_own_removal_of_the_observed_path(self, tmp_path, operation):
        target = tmp_path / "code.py"
        target.write_text("original\n")
        policy = sandbox_executor(workspace_root=tmp_path, enabled=False)
        _success(await read_file("code.py", sandbox=policy))

        if operation == "move":
            _success(await move_path("code.py", "backup.py", sandbox=policy))
        else:
            _success(await delete_path("code.py", sandbox=policy))

        _success(await write_file("code.py", "new file\n", sandbox=policy))
        assert target.read_text() == "new file\n"

    def test_edit_does_not_publish_over_a_change_during_temp_file_write(self, tmp_path, monkeypatch):
        target = tmp_path / "code.py"
        target.write_text("original")
        fsync = filesystem_operations.os.fsync

        def modify_before_publish(fd):
            fsync(fd)
            target.write_text("concurrent edit")

        monkeypatch.setattr(filesystem_operations.os, "fsync", modify_before_publish)
        result = filesystem_operations.execute(
            "edit", {"path": str(target), "old_text": "original", "new_text": "agent edit"},
        )
        assert result["error"]["code"] == "content_changed"
        assert target.read_text() == "concurrent edit"
        assert list(tmp_path.iterdir()) == [target]

    async def test_missing_file_observation_allows_recreation_and_guards_a_new_file(self, tmp_path):
        target = tmp_path / "code.py"
        target.write_text("old file")
        policy = sandbox_executor(workspace_root=tmp_path, enabled=False)
        _success(await read_file("code.py", sandbox=policy))
        target.unlink()
        assert _failure(await read_file("code.py", sandbox=policy)).error.code == "file_not_found"

        target.write_text("concurrent creation")
        result = await write_file("code.py", "agent file", sandbox=policy)
        assert _failure(result).error.code == "content_changed"
        assert target.read_text() == "concurrent creation"

        target.unlink()
        _success(await write_file("code.py", "recreated", sandbox=policy))
        assert target.read_text() == "recreated"

    @pytest.mark.asyncio
    async def test_exact_edit_rejects_ambiguous_match(self, tmp_path):
        path = tmp_path / "code.py"
        path.write_text("name = 1\nname = 2\n", encoding="utf-8")

        ambiguous = await edit_file(str(path), "name", "value")
        replaced = await edit_file(
            str(path), "name", "value", replace_all=True
        )

        assert _failure(ambiguous).error.code == "ambiguous_edit"
        replaced_data = json.loads(_text(replaced))
        assert replaced_data["replacements"] == 2
        assert path.read_text(encoding="utf-8") == "value = 1\nvalue = 2\n"

    @pytest.mark.asyncio
    async def test_patch_rejects_bad_hunks(self, tmp_path):
        path = tmp_path / "code.py"
        path.write_text("one\ntwo\n", encoding="utf-8")
        valid = (
            "--- a/code.py\n+++ b/code.py\n"
            "@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n"
        )
        invalid = (
            "--- a/code.py\n+++ b/code.py\n"
            "@@ -1,9 +1,1 @@\n missing\n"
        )

        applied = await patch_file(str(path), valid)
        rejected = await patch_file(str(path), invalid)

        _success(applied)
        assert _failure(rejected).error.code == "patch_failed"
        assert path.read_text(encoding="utf-8") == "one\nTWO\n"

    @pytest.mark.asyncio
    async def test_patch_rejects_a_matching_hunk_at_a_different_line(self, tmp_path):
        path = tmp_path / "code.py"
        original = b"extra\r\none\r\n"
        path.write_bytes(original)
        header = "--- a/code.py\n+++ b/code.py\n"
        stale = "@@ -1 +1 @@\n-one\r\n+ONE\r\n"
        rejected = await patch_file(str(path), header + stale)
        assert _failure(rejected).error.code == "patch_failed"
        assert path.read_bytes() == original

        _success(await patch_file(str(path), header + stale.replace("-1 +1", "-2 +2")))
        assert path.read_bytes() == b"extra\r\nONE\r\n"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "old_header,new_header",
        [
            ("--- code.py", "+++ code.py"),
            ("--- a/code.py", "+++ b/code.py"),
            ("--- a/repo/src/code.py", "+++ b/repo/src/code.py"),
            ('--- "a/code.py"', '+++ "b/code.py"'),
            ("--- a\\repo\\code.py", "+++ b\\repo\\code.py"),
        ],
    )
    async def test_patch_accepts_standard_header_forms(
        self, tmp_path, old_header, new_header
    ):
        path = tmp_path / "code.py"
        path.write_text("one\ntwo\n", encoding="utf-8")
        result = await patch_file(
            str(path),
            f"{old_header}\n{new_header}\n@@ -1,2 +1,2 @@\n one\n-two\n+TWO\n",
        )
        _success(result)
        assert path.read_text(encoding="utf-8") == "one\nTWO\n"

    @pytest.mark.asyncio
    async def test_patch_reports_the_offending_header_when_names_disagree(self, tmp_path):
        path = tmp_path / "code.py"
        original = "one\ntwo\n"
        path.write_text(original, encoding="utf-8")
        rejected = await patch_file(
            str(path), "--- a/code.py\n+++ b/other.py\n@@ -1 +0,0 @@\n-one\n"
        )
        error = _failure(rejected).error
        assert error.code == "patch_path_mismatch"
        assert "other.py" in error.message
        assert "code.py" in error.message
        assert path.read_text(encoding="utf-8") == original

    @pytest.mark.asyncio
    async def test_patch_creates_and_deletes_a_file_without_a_trailing_newline(self, tmp_path):
        path = tmp_path / "notes.txt"
        no_newline = "\\ No newline at end of file\n"
        _success(
            await patch_file(
                str(path),
                "--- /dev/null\n+++ b/notes.txt\n@@ -0,0 +1 @@\n+中文\n" + no_newline,
            )
        )
        assert path.read_bytes() == "中文".encode()

        _success(
            await patch_file(
                str(path),
                "--- a/notes.txt\n+++ /dev/null\n@@ -1 +0,0 @@\n-中文\n" + no_newline,
            )
        )
        assert not path.exists()

    @pytest.mark.asyncio
    async def test_directory_lifecycle(self, tmp_path):
        source = tmp_path / "source"
        made = await make_directory(str(source))
        (source / "file.txt").write_text("content", encoding="utf-8")
        copied = tmp_path / "copied"
        moved = tmp_path / "moved"

        copy_result = await copy_path(str(source), str(copied))
        move_result = await move_path(str(copied), str(moved))
        delete_result = await delete_path(str(moved), recursive=True)

        for result in (made, copy_result, move_result, delete_result):
            _success(result)
        assert source.exists()
        assert not moved.exists()


class TestFilesystemSandboxContract:
    @pytest.mark.asyncio
    async def test_host_and_bwrap_return_the_same_read_contract(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        (workspace / "sample.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        policy = sandbox_executor(workspace_root=workspace)
        if not policy.backend_available:
            pytest.skip("bubblewrap is not installed")

        host = await read_file("sample.txt", sandbox=sandbox_executor(
            enabled=False, workspace_root=workspace
        ))
        isolated = await read_file("sample.txt", sandbox=policy)

        _success(isolated)
        assert _text(isolated) == _text(host)

        directory = await read_file(".", sandbox=policy, max_entries=1, include_hidden=False)
        assert json.loads(_text(directory))["entries"][0]["name"] == "sample.txt"

    @pytest.mark.asyncio
    async def test_real_bwrap_mutation_lifecycle(self, tmp_path):
        workspace = tmp_path / "workspace"
        workspace.mkdir()
        policy = sandbox_executor(workspace_root=workspace)
        if not policy.backend_available:
            pytest.skip("bubblewrap is not installed")

        _success(await make_directory("tree", sandbox=policy))
        created = await write_file("tree/code.py", "one\n", sandbox=policy)
        edited = await edit_file("tree/code.py", "one", "two", sandbox=policy)
        patched = await patch_file(
            "tree/code.py",
            "--- a/code.py\n+++ b/code.py\n@@ -1 +1 @@\n-two\n+TWO\n",
            sandbox=policy,
        )
        copied = await copy_path("tree/code.py", "copy.py", sandbox=policy)
        moved = await move_path("copy.py", "moved.py", sandbox=policy)
        deleted_file = await delete_path("moved.py", sandbox=policy)
        deleted_tree = await delete_path("tree", recursive=True, sandbox=policy)

        for result in (
            created, edited, patched, copied, moved, deleted_file, deleted_tree,
        ):
            _success(result)
        assert not (workspace / "tree").exists()
        assert not (workspace / "moved.py").exists()
