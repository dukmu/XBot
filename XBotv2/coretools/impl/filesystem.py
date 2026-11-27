"""Merged filesystem tools: ``read``, ``edit``, ``path``, ``search``.

The four model-facing tools replace the previous granular wrappers:

- ``read``: UTF-8 text, binary bytes, stat metadata, image open, or directory
  listing (``mode``).
- ``edit``: write a whole file, replace exact text, or apply a unified diff
  (``mode``).
- ``path``: move, copy, delete, or create a path (``operation``).
- ``search``: content regex search or name glob (``mode``).

The sandbox backend keeps its canonical per-operation dispatch; each merged
tool selects the operation from its ``mode`` / ``operation`` argument, so
permissions resolve per call.
"""

from __future__ import annotations

import base64
import json
from collections.abc import Awaitable, Callable
from dataclasses import replace
from contextlib import nullcontext
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary
import httpx
from pydantic import JsonValue
from XBotv2.core.api.artifacts import ArtifactKind, ArtifactStorePort
from XBotv2.core.api.parts import MediaPart, TextPart
from XBotv2.core.api.tools import (
    FileChangeOutput,
    Tool,
    ToolError,
    ToolFailed,
    ToolOutput,
    ToolSucceeded,
)
from XBotv2.core.api.filesystem import PATH_ACCESS, execute
from XBotv2.coretools.api.execution import FilesystemExecutor as SandboxPort

_FILE_VERSIONS: WeakKeyDictionary[SandboxPort, dict[str, str]] = WeakKeyDictionary()
_AuthorizeURL = Callable[[str], Awaitable[str | None]]


def _success(text: str, *, artifacts=(), media=()) -> ToolSucceeded:
    parts = [TextPart(text=text)]
    parts.extend(MediaPart(artifact=ref) for ref in media)
    return ToolSucceeded(output=ToolOutput(parts=tuple(parts), artifacts=tuple(artifacts)))


def _failure_result(code: str, message: str) -> ToolFailed:
    return ToolFailed(error=ToolError(code=code, message=message), output=ToolOutput())


# ----------------------------------------------------------------------
# read: utf8 / binary / stat / image / list
# ----------------------------------------------------------------------


async def read(
    path: str,
    mode: Literal["auto", "utf8", "binary", "stat", "media", "list"] = "auto",
    offset: int = 0,
    limit: int = 2000,
    char_offset: int = 0,
    max_chars: int = 12000,
    line_numbers: bool = False,
    url: str | None = None,
    data: str | None = None,
    media_type: str | None = None,
    recursive: bool = False,
    max_entries: int = 500,
    include_hidden: bool = True,
    *,
    sandbox: SandboxPort | None = None,
    artifacts: ArtifactStorePort | None = None,
    authorize_media_url: _AuthorizeURL | None = None,
) -> ToolSucceeded | ToolFailed:
    """Read file content, bytes, metadata, an image, or a directory listing.

    ``mode`` selects the operation:

    - ``auto`` (default): use a bounded listing for a directory and a text
      read for a file.
    - ``utf8``: bounded UTF-8 text read with line/character limits.
      Non-UTF-8 files return metadata (MIME, size, SHA-256, image dimensions)
      instead of binary content. Continue truncated reads from the returned
      next offsets. Runtime artifact paths are absolute and read-only.
    - ``binary``: return raw bytes as base64 with metadata; the model sees the
      encoding sidecar, not the payload.
    - ``stat``: return metadata for a file, directory, or symlink without
      reading content.
    - ``media``: open one media item by its type (``path``, ``url``, or
      base64 ``data``) and make it visible to the model as a native part.
      Images are supported today.
    - ``list``: list a directory's entries with bounded metadata; recursive
      traversal stops at ``max_entries`` and never follows symlinks.

    Args:
        path: Workspace-relative or absolute path allowed by sandbox policy.
        mode: Operation to perform.
        offset: Zero-based first line for text reads.
        limit: Maximum lines for text reads.
        char_offset: Character offset within the first selected line.
        max_chars: Maximum raw characters returned for text reads.
        line_numbers: Prefix displayed text with one-based line numbers.
        url: Media URL (media). The thread must allow outbound media requests.
        data: Base64 media bytes or ``data:*;base64,`` URL (media).
        media_type: Required when ``data`` cannot be inferred (media).
        recursive: Include descendants in directory listings.
        max_entries: Maximum returned directory entries.
        include_hidden: Include names beginning with a dot in directory listings.
    """
    managed = await artifacts.reference_path(path) if artifacts is not None else None
    references = (managed,) if managed is not None else ()
    immutable_roots = artifacts.managed_roots() if artifacts is not None else ()
    directory_options: dict[str, JsonValue] = {
        "recursive": recursive,
        "max_entries": max_entries,
        "include_hidden": include_hidden,
    }
    use = artifacts.resolve_path(path) if artifacts is not None else nullcontext(path)
    async with use as path:
        if mode in {"auto", "utf8"}:
            args: dict[str, JsonValue] = {
                "path": path,
                "offset": offset,
                "limit": limit,
                "char_offset": char_offset,
                "max_chars": max_chars,
            }
            if mode == "auto":
                args["directory_options"] = directory_options
            result = await _operation("read", args, sandbox, immutable_roots=immutable_roots)
            if not result.get("ok"):
                return _failure(result)
            if result.get("kind") == "directory":
                return _success(json.dumps(result, ensure_ascii=False, sort_keys=True))
            content = str(result.pop("content", ""))
            if result.get("changed_since_last_observation"):
                content = (
                    "File changed since the previous read. The content and metadata "
                    f"below are current.\n{content}"
                )
            if not result.get("is_text", True):
                image = result.get("image") or {}
                dimensions = (
                    f", {image.get('width')}x{image.get('height')} {image.get('format')}"
                    if image else ""
                )
                return _success(
                    f"Non-text file: {path} ({result.get('media_type')}, "
                    f"{result.get('size_bytes')} bytes{dimensions}, "
                    f"sha256={result.get('sha256')})", artifacts=references,
                )
            if line_numbers:
                content = _with_line_numbers(content, offset + 1)
            if result.get("truncated_after"):
                content += (
                    f"\n[read truncated; continue with offset={result['next_offset']} "
                    f"and char_offset={result['next_char_offset']}]"
                )
            return _success(content, artifacts=references)
        if mode == "binary":
            result = await _operation("read_bytes", {"path": path}, sandbox, immutable_roots=immutable_roots)
            if not result.get("ok"):
                return _failure(result)
            return _success(
                f"Binary file: {path} ({result.get('size_bytes')} bytes, "
                f"sha256={result.get('sha256')}, base64 in data)", artifacts=references,
            )
        if mode == "stat":
            return await _structured_operation("stat", {"path": path}, sandbox, immutable_roots=immutable_roots, artifacts=references)
        if mode == "media":
            return await _read_media(
                path=path,
                url=url,
                data=data,
                media_type=media_type,
                sandbox=sandbox,
                artifacts=artifacts,
                authorize_media_url=authorize_media_url,
            )
        if mode == "list":
            return await _structured_operation(
                "list",
                {"path": path, **directory_options},
                sandbox,
            )
        return _failure_result("invalid_mode", f"Unknown read mode: {mode}")


MAX_CONTENT_BYTES = 25 * 1024 * 1024
SUPPORTED_IMAGE_TYPES = frozenset({
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
})


class _ImageError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


async def _read_media(
    path: str,
    url: str | None,
    data: str | None,
    media_type: str | None,
    sandbox: SandboxPort | None,
    artifacts: ArtifactStorePort | None,
    authorize_media_url: _AuthorizeURL | None,
) -> ToolSucceeded | ToolFailed:
    """Open one media item by type and make it visible to the model.

    ``read(mode=media)`` is the single model-facing content tool. Exactly one
    of ``path``, ``url``, or ``data`` is required; images (GIF, JPEG, PNG,
    WebP) are supported today. Bytes are stored under
    the thread media ArtifactStore and returned as a model-visible part.
    """
    sources = [value for value in (path, url, data) if value]
    if len(sources) != 1:
        return _failure_result(
            "invalid_content_source",
            "read media mode requires exactly one of path, url, or data",
        )
    try:
        if url is not None:
            payload, media_type = await _read_image_url(url, media_type, authorize_media_url)
        elif path:
            payload, media_type = await _read_image_path(
                path, media_type, sandbox
            )
        else:
            payload, media_type = _decode_image_data(
                str(data or ""), media_type
            )
        if len(payload) > MAX_CONTENT_BYTES:
            return _failure_result(
                "content_too_large",
                f"Content exceeds {MAX_CONTENT_BYTES} bytes",
            )
        selected = _image_type(payload, media_type)
        if artifacts is None:
            raise _ImageError(
                "content_storage_unavailable",
                "Session artifact storage is not available",
            )
        ref = await artifacts.put(
            ArtifactKind.MEDIA,
            payload,
            media_type=selected,
        )
    except _ImageError as exc:
        return _failure_result(exc.code, exc.message)

    return _success(
        f"Image content loaded: {selected} ({len(payload)} bytes)",
        media=(ref,),
    )


async def _read_image_path(
    path: str,
    media_type: str | None,
    sandbox: SandboxPort | None,
) -> tuple[bytes, str | None]:
    data = await _operation("read_bytes", {"path": path}, sandbox)
    if not data.get("ok"):
        error = data.get("error") or {}
        raise _ImageError(
            str(error.get("code") or "read_failed"),
            str(error.get("message") or "Unable to read path"),
        )
    size = int(data.get("size_bytes") or 0)
    if size > MAX_CONTENT_BYTES:
        raise _ImageError(
            "content_too_large",
            f"Content exceeds {MAX_CONTENT_BYTES} bytes",
        )
    encoded = data.get("base64")
    if not isinstance(encoded, str):
        raise _ImageError(
            "invalid_result",
            "Filesystem backend returned no base64 content",
        )
    return (
        base64.b64decode(encoded),
        media_type or str(data.get("media_type") or ""),
    )


async def _read_image_url(
    url: str,
    media_type: str | None,
    authorize_url: _AuthorizeURL | None,
) -> tuple[bytes, str | None]:
    if authorize_url is None:
        raise _ImageError(
            "network_disabled", "Network media access is disabled for this thread"
        )

    async def check_request(request: httpx.Request) -> None:
        destination = str(request.url)
        _validate_media_url(destination)
        reason = await authorize_url(destination)
        if reason is not None:
            raise _ImageError("network_disabled", reason or "Network media access was denied")

    url = url.strip()
    _validate_media_url(url)
    async with httpx.AsyncClient(
        timeout=30.0, follow_redirects=True, event_hooks={"request": [check_request]}
    ) as client:
        try:
            async with client.stream(
                "GET",
                url,
                headers={
                    "User-Agent": "XBotv2/0.2 read tool",
                    "Accept": "image/*",
                },
            ) as response:
                if response.status_code >= 400:
                    raise _ImageError(
                        "url_error",
                        f"URL returned HTTP {response.status_code}",
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > MAX_CONTENT_BYTES:
                        raise _ImageError(
                            "content_too_large",
                            f"Content exceeds {MAX_CONTENT_BYTES} bytes",
                        )
                    chunks.append(chunk)
                content_type = response.headers.get(
                    "content-type",
                    "",
                ).split(";", 1)[0].strip().lower() or None
        except _ImageError:
            raise
        except Exception as exc:
            raise _ImageError("url_error", f"URL fetch failed: {exc}") from exc
    return b"".join(chunks), media_type or content_type


def _validate_media_url(url: str) -> None:
    try:
        parsed = urlsplit(url)
        if (
            parsed.scheme in {"http", "https"}
            and parsed.hostname
            and parsed.username is None
            and parsed.password is None
        ):
            return
    except ValueError:
        pass
    raise _ImageError("invalid_url", "URL must be an http or https image URL")


def _decode_image_data(
    value: str,
    media_type: str | None,
) -> tuple[bytes, str | None]:
    raw = value.strip()
    if raw.startswith("data:"):
        header, separator, encoded = raw.partition(",")
        if not separator or not header.endswith(";base64"):
            raise _ImageError(
                "invalid_data_url",
                "data URLs must use base64 encoding",
            )
        header_media_type = header[5:-len(";base64")] or ""
        media_type = media_type or header_media_type
        encoded = "".join(encoded.split())
    else:
        encoded = "".join(raw.split())
    try:
        payload = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError) as exc:
        raise _ImageError("invalid_base64", "data is not valid base64") from exc
    if not payload:
        raise _ImageError("empty_content", "data contains no image bytes")
    return payload, media_type


def _image_type(payload: bytes, media_type: str | None) -> str:
    inferred = _infer_image_type(payload)
    if inferred is None:
        hint = (
            " Provide media_type for base64 input."
            if media_type is None
            else ""
        )
        raise _ImageError(
            "unsupported_content",
            f"Unsupported or unrecognized image content{hint}",
        )
    selected = (media_type or inferred).strip().lower()
    if selected not in SUPPORTED_IMAGE_TYPES:
        raise _ImageError(
            "unsupported_content",
            f"Unsupported image type {selected}",
        )
    if selected != inferred:
        raise _ImageError(
            "content_type_mismatch",
            f"Content is {inferred}, not {selected}",
        )
    return selected


def _infer_image_type(payload: bytes) -> str | None:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    return None


# ----------------------------------------------------------------------
# edit: write / replace / patch
# ----------------------------------------------------------------------


async def edit(
    path: str,
    mode: Literal["write", "replace", "patch"] = "replace",
    content: str | None = None,
    old_text: str | None = None,
    new_text: str | None = None,
    replace_all: bool = False,
    patch: str | None = None,
    *,
    sandbox: SandboxPort | None = None,
    review_workspace: Callable[[], Path | None] | None = None,
) -> ToolSucceeded | ToolFailed:
    """Edit one UTF-8 file: write whole content, replace text, or apply a diff.

    ``mode`` selects the operation:

    - ``write``: atomically create or completely replace the file with
      ``content``. Parent directories are created; existing non-UTF-8 files
      are rejected.
    - ``replace`` (default): atomically replace exact ``old_text`` with
      ``new_text``; fails when the match is absent or ambiguous unless
      ``replace_all`` is set.
    - ``patch``: apply a validated single-file unified diff in ``patch``.

    A file observed earlier by ``read`` in utf8 or stat mode is protected
    against external changes by its last content hash. External modification
    returns ``content_changed``; either read mode refreshes the hash. Replace
    always matches ``old_text`` against the file's current content, not against
    a stored copy.

    Args:
        path: Existing text file to edit.
        mode: Operation to perform.
        content: Complete UTF-8 file content (write).
        old_text: Exact non-empty text expected in the file (replace).
        new_text: Replacement text (replace).
        replace_all: Replace every occurrence instead of requiring one match
            (replace).
        patch: Complete unified diff with file headers and at least one hunk
            (patch).
    """
    workspace = review_workspace() if review_workspace is not None else None
    if mode == "write":
        if content is None:
            return _failure_result(
                "invalid_arguments", "write mode requires content"
            )
        return await _structured_operation(
            "write", {"path": path, "content": content}, sandbox, review_workspace=workspace
        )
    if mode == "replace":
        if old_text is None or new_text is None:
            return _failure_result(
                "invalid_arguments",
                "replace mode requires old_text and new_text. To write a whole file, set mode to write and pass content.",
            )
        return await _structured_operation(
            "edit",
            {
                "path": path,
                "old_text": old_text,
                "new_text": new_text,
                "replace_all": replace_all,
            },
            sandbox,
            review_workspace=workspace,
        )
    if mode == "patch":
        if patch is None:
            return _failure_result(
                "invalid_arguments", "patch mode requires a patch"
            )
        return await _structured_operation(
            "patch", {"path": path, "patch": patch}, sandbox, review_workspace=workspace
        )
    return _failure_result("invalid_mode", f"Unknown edit mode: {mode}")


# ----------------------------------------------------------------------
# path: move / copy / delete / mkdir
# ----------------------------------------------------------------------


async def path(
    operation: Literal["move", "copy", "delete", "mkdir"] = "mkdir",
    path: str = "",
    source: str | None = None,
    destination: str | None = None,
    overwrite: bool = False,
    recursive: bool = False,
    parents: bool = True,
    *,
    sandbox: SandboxPort | None = None,
) -> ToolSucceeded | ToolFailed:
    """Manage filesystem paths: move, copy, delete, or create a directory.

    ``operation`` selects the action:

    - ``move``: move or rename ``source`` to ``destination``.
    - ``copy``: copy ``source`` to ``destination`` without decoding content.
    - ``delete``: delete ``path`` (non-empty directories require
      ``recursive=true``).
    - ``mkdir``: create an empty directory at ``path``.

    Args:
        operation: Action to perform.
        path: Target path for delete/mkdir.
        source: Existing source path for move/copy.
        destination: New path for move/copy; its parent is created automatically.
        overwrite: Remove an existing destination before moving/copying.
        recursive: Recursively delete a non-empty directory (delete).
        parents: Create missing parent directories (mkdir).
    """
    if operation in ("move", "copy"):
        if source is None or destination is None:
            return _failure_result(
                "invalid_arguments", f"{operation} requires source and destination"
            )
        return await _structured_operation(
            operation,
            {"source": source, "destination": destination, "overwrite": overwrite},
            sandbox,
        )
    if operation == "delete":
        if not path:
            return _failure_result("invalid_arguments", "delete requires path")
        return await _structured_operation(
            "delete", {"path": path, "recursive": recursive}, sandbox
        )
    if operation == "mkdir":
        if not path:
            return _failure_result("invalid_arguments", "mkdir requires path")
        return await _structured_operation(
            "mkdir", {"path": path, "parents": parents}, sandbox
        )
    return _failure_result("invalid_operation", f"Unknown path operation: {operation}")


# ----------------------------------------------------------------------
# search: content / name
# ----------------------------------------------------------------------


async def search(
    pattern: str,
    path: str = ".",
    mode: Literal["content", "name"] = "content",
    glob: str | None = None,
    max_results: int = 40,
    case_sensitive: bool = True,
    literal: bool = False,
    include_hidden: bool = False,
    exclude: list[str] | None = None,
    max_line_chars: int = 1000,
    kind: Literal["file", "directory", "any"] = "file",
    *,
    sandbox: SandboxPort | None = None,
) -> ToolSucceeded | ToolFailed:
    """Search UTF-8 content or find paths by glob.

    ``mode`` selects the operation:

    - ``content`` (default): regex (or literal) search over UTF-8 files with
      bounded structured matches (path, line, column, clipped text).
    - ``name``: find paths recursively by glob pattern.

    Traversal stops at ``max_results``, skips symlinks and common dependency
    directories by default, and ignores non-UTF-8 files (content mode). Use
    a path or glob to narrow broad searches. A truncated result is a sample
    of the matches.

    Args:
        pattern: Regular expression (content) or glob (name).
        path: File to search, or root directory to search recursively.
        mode: Operation to perform.
        glob: Optional glob matched against relative paths or basenames (content).
        max_results: Maximum matches; must be at least one.
        case_sensitive: Use case-sensitive matching (content).
        literal: Escape ``pattern`` instead of interpreting it as regex (content).
        include_hidden: Search dotfiles and dot-directories.
        exclude: Directory or file names to skip during traversal.
        max_line_chars: Maximum text retained for each match (content).
        kind: Return files, directories, or both (name).
    """
    if mode == "content":
        return await _structured_operation(
            "search",
            {
                "pattern": pattern,
                "path": path,
                "glob": glob,
                "max_results": max_results,
                "case_sensitive": case_sensitive,
                "literal": literal,
                "include_hidden": include_hidden,
                "exclude": exclude,
                "max_line_chars": max_line_chars,
            },
            sandbox,
        )
    if mode == "name":
        return await _structured_operation(
            "find",
            {
                "pattern": pattern,
                "path": path,
                "max_results": max_results,
                "kind": kind,
                "include_hidden": include_hidden,
                "exclude": exclude,
            },
            sandbox,
        )
    return _failure_result("invalid_mode", f"Unknown search mode: {mode}")


# ----------------------------------------------------------------------
# Shared dispatch helpers
# ----------------------------------------------------------------------


class _WorkspaceExecutor:
    enabled = False

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve()

    def resolve_filesystem_args(self, operation, args):
        resolved = dict(args)
        for field, _access in PATH_ACCESS.get(operation, ()):
            path = Path(str(args[field])).expanduser()
            resolved[field] = str(path if path.is_absolute() else self.workspace / path)
        return resolved

    def check_filesystem_access(self, operation, args):
        return []


def filesystem_tools(
    sandbox: SandboxPort | None,
    artifacts: ArtifactStorePort | None = None,
    *,
    review_workspace: Callable[[], Path | None] | None = None,
    workspace: Path | None = None,
    select_executor=None,
    authorize_media_url: _AuthorizeURL | None = None,
) -> tuple[Tool, ...]:
    """Build the merged filesystem Tools for one session sandbox."""
    kinds = {
        "read": "read",
        "edit": "edit",
        "path": "read",
        "search": "search",
    }
    # Selector arguments: what a session grant minted from one call covers.
    selectors = {
        "read": ("path", "mode", "url"),
        "edit": ("path", "mode", "overwrite", "recursive", "parents"),
        "path": (
            "operation", "source", "destination",
            "overwrite", "recursive", "parents", "mode",
        ),
        "search": ("pattern", "path", "mode"),
    }
    tools = (
        ("read", read, {"artifacts": artifacts, "authorize_media_url": authorize_media_url}),
        ("edit", edit, {"review_workspace": review_workspace}),
        ("path", path, {}),
        ("search", search, {}),
    )
    def bind(function, options):
        async def invoke(**kwargs):
            selected = await select_executor() if select_executor is not None else sandbox
            if selected is None and workspace is not None:
                selected = base_executor
            return await function(sandbox=selected, **options, **kwargs)
        return invoke

    base_executor = _WorkspaceExecutor(workspace) if workspace is not None else None
    return tuple(
        replace(
            Tool.from_function(function, name=name),
            function=bind(function, options),
            kind=kinds[name],
            grant_selectors=selectors[name],
        )
        for name, function, options in tools
    )


async def _structured_operation(
    operation: str,
    args: dict[str, JsonValue],
    sandbox: SandboxPort | None,
    *,
    immutable_roots=(),
    artifacts=(),
    review_workspace: Path | None = None,
) -> ToolSucceeded | ToolFailed:
    data = await _operation(
        operation, args, sandbox, immutable_roots=immutable_roots, review_workspace=review_workspace
    )
    if not data.get("ok"):
        return _failure(data)
    raw_change = data.pop("file_change", None)
    result = _success(json.dumps(data, ensure_ascii=False, sort_keys=True), artifacts=artifacts)
    if isinstance(raw_change, dict):
        return ToolSucceeded(
            output=result.output.model_copy(
                update={
                    "structured": FileChangeOutput.model_validate(raw_change),
                }
            )
        )
    return result


async def _operation(
    operation: str,
    args: dict[str, JsonValue],
    sandbox: SandboxPort | None,
    *,
    immutable_roots=(),
    review_workspace: Path | None = None,
) -> dict[str, JsonValue]:
    resolved = _resolved_args(operation, args, sandbox)
    path = resolved.get("path")
    versions = (
        _FILE_VERSIONS.setdefault(sandbox, {})
        if sandbox is not None and not (
            isinstance(path, str)
            and any(Path(path).is_relative_to(root) for root in immutable_roots)
        )
        else None
    )

    effective_args = dict(resolved)
    if review_workspace is not None and isinstance(path, str):
        target = Path(path).resolve()
        if target.is_relative_to(review_workspace) and (
            sandbox is None
            or not sandbox.enabled
            or not sandbox.check_filesystem_access("read", {"path": path})
        ):
            effective_args["review_path"] = target.relative_to(review_workspace).as_posix()
    if (
        versions is not None
        and isinstance(path, str)
        and operation in {"write", "edit", "patch"}
        and path in versions
    ):
        effective_args["expected_sha256"] = versions[path]

    if sandbox is not None and sandbox.enabled:
        result = _parse_result(await sandbox.filesystem(operation, effective_args))
    else:
        result = execute(
            operation,
            _resolved_args(operation, effective_args, sandbox),
        )

    if (
        not result.get("ok")
        or (result.get("kind") == "directory" and operation == "read")
        or versions is None
        or not isinstance(path, str)
        or operation not in {"read", "stat", "write", "edit", "patch"}
    ):
        return result

    current = result.get("sha256")
    previous = versions.get(path)
    if (
        operation in {"read", "stat"}
        and path in versions
        and previous != current
    ):
        result["changed_since_last_observation"] = True
        result["previous_sha256"] = previous
    if isinstance(current, str):
        versions[path] = current
    else:
        versions.pop(path, None)
    return result


def _resolved_args(
    operation: str,
    args: dict[str, JsonValue],
    sandbox: SandboxPort | None,
) -> dict[str, JsonValue]:
    if sandbox is not None:
        return sandbox.resolve_filesystem_args(operation, args)
    resolved = dict(args)
    for field, _access in PATH_ACCESS.get(operation, ()):
        resolved[field] = str(
            Path(str(args[field])).expanduser().absolute()
        )
    return resolved


def _parse_result(value: str) -> dict[str, JsonValue]:
    try:
        result = json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return {
            "ok": False,
            "error": {
                "code": "invalid_result",
                "message": "Filesystem backend returned invalid JSON",
            },
        }
    return result if isinstance(result, dict) else {
        "ok": False,
        "error": {"code": "invalid_result", "message": "Filesystem backend returned a non-object"},
    }


def _failure(data: dict[str, JsonValue]) -> ToolFailed:
    error = data.get("error") or {}
    return _failure_result(
        str(error.get("code") or "filesystem_error"),
        str(error.get("message") or "Filesystem operation failed"),
    )

def _with_line_numbers(content: str, first_line: int) -> str:
    lines = content.splitlines(keepends=True)
    if not lines:
        return content
    width = len(str(first_line + len(lines) - 1))
    return "".join(
        f"{number:>{width}}: {line}"
        for number, line in enumerate(lines, first_line)
    )


__all__ = [
    "edit",
    "filesystem_tools",
    "path",
    "read",
    "search",
]
