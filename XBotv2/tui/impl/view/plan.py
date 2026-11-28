"""Plan the widget changes between two transcript windows."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ViewPlan:
    """Which ids the view should be showing after this render."""

    mounted: tuple[str, ...]
    mount: tuple[str, ...]
    remove: tuple[str, ...]
    at_tail: bool


def plan_entries(window: tuple[str, ...], current: tuple[str, ...], *, at_tail: bool) -> ViewPlan:
    if window == current:
        return ViewPlan(mounted=window, mount=(), remove=(), at_tail=at_tail)
    positions = {entry_id: index for index, entry_id in enumerate(window)}
    inside = [positions[entry_id] for entry_id in current if entry_id in positions]
    if inside and any(index != inside[0] + offset for offset, index in enumerate(inside)):
        return ViewPlan(mounted=window, mount=window, remove=current, at_tail=at_tail)

    mounted = set(current)
    return ViewPlan(
        mounted=window,
        mount=tuple(entry_id for entry_id in window if entry_id not in mounted),
        remove=tuple(entry_id for entry_id in current if entry_id not in positions),
        at_tail=at_tail,
    )
