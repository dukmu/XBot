"""Declarations for the process, session and thread parts of a plugin."""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from xcore.api.plugins import PluginDef
from xcore.api.services import ServiceKey, service_name


@dataclass(frozen=True, slots=True)
class Facet:
    definition: PluginDef
    supports_subagents: bool = False
    required_in_subagents: bool = False


def facet(
    *,
    inject: Sequence[ServiceKey | str] = (),
    optional: Sequence[ServiceKey | str] = (),
    provide: Sequence[ServiceKey | str] = (),
    config: type | None = None,
    supports_subagents: bool = False,
    required_in_subagents: bool = False,
) -> Callable[[Callable[..., Any]], Facet]:
    """Declare dependencies and lifecycle policy with the mounted callable."""
    if required_in_subagents and not supports_subagents:
        raise ValueError("A required child facet must support subagents")
    dependencies = {service_name(key): False for key in optional}
    dependencies.update((service_name(key), True) for key in inject)
    provided = tuple(service_name(key) for key in provide)

    def declare(apply: Callable[..., Any]) -> Facet:
        definition = PluginDef(
            apply.__name__, apply, apply, config, MappingProxyType(dependencies), provided,
        )
        return Facet(definition, supports_subagents, required_in_subagents)

    return declare
