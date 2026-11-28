"""Shared application error types used across entry points."""

from __future__ import annotations

from pydantic import JsonValue


class OperationError(RuntimeError):
    """A use case was rejected with a stable machine code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        details: dict[str, JsonValue] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.details = details or {}
