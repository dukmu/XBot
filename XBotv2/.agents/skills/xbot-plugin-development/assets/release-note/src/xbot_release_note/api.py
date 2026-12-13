from dataclasses import dataclass

from xcore.api.events import EventKey


@dataclass(frozen=True, slots=True)
class ReleaseNoteSaved:
    characters: int


RELEASE_NOTE_SAVED = EventKey[ReleaseNoteSaved]("example.release-note/saved")
