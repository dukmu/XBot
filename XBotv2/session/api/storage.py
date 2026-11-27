"""Session identity and explicit selection persistence contract."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from xcore.api.events import EventKey
from xcore.api.services import ServiceKey
from XBotv2.core.api.paths import SessionPaths
from XBotv2.persistence.api.contracts import WriteLease


class ThreadFacts(BaseModel):
    """Saved reference and explicit user choices, never a resolved Agent copy."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    agent_ref: str = ""
    provider_override: str | None = None
    model_override: str | None = None
    effort_override: str | None = None
    parent_thread_id: str = ""
    workspace_root: str = ""
    title: str = ""


class ThreadRepository(Protocol):
    async def load(self) -> ThreadFacts | None: ...
    async def remember(self, facts: ThreadFacts) -> None: ...
    async def ensure(self) -> None: ...
    async def persisted(self) -> bool: ...
    async def session_title(self) -> str: ...


THREAD_REPOSITORY: ServiceKey[ThreadRepository] = ServiceKey("thread_repository")
SESSION_LEASE: ServiceKey[WriteLease] = ServiceKey("session_lease")


@dataclass(frozen=True, slots=True)
class StagedThread:
    session_id: str
    thread_id: str
    lease: WriteLease


def saved_workspace(session: SessionPaths) -> Path | None:
    """Read the native session's directory before the application starts."""
    from XBotv2.session.impl.storage import read_saved_workspace

    return read_saved_workspace(session)


@dataclass(slots=True)
class CopySession:
    source_session_id: str
    target_session_id: str
    thread_ids: tuple[str, ...]
    target_lease: WriteLease
    source_lease: WriteLease
    owners: frozenset[str]
    completed: set[str] = field(default_factory=set)


COPY_SESSION: EventKey[CopySession] = EventKey("session/copy")
SESSION_DISCARDING: EventKey[str] = EventKey("session/discarding")
