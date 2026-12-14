"""Registry of event sinks by the name used in ``EVENT_SINKS`` (spec §5).

To add a sink, add its module in this package and one entry to :data:`SINK_TYPES`.
``marten.config`` validates ``EVENT_SINKS`` against this registry, so sink modules must not
import ``marten.config`` at runtime (only under ``TYPE_CHECKING``).
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

from marten.events.sinks import seq
from marten.events.sinks.base import Sink

if TYPE_CHECKING:
    from marten.config import Settings


@dataclass(frozen=True, slots=True)
class SinkType:
    """How to check settings for and create one kind of sink."""

    required_settings: tuple[str, ...]
    """``Settings`` field names that must be set when the sink is listed in ``EVENT_SINKS``."""

    create: Callable[["Settings"], Sink]
    """Build the sink from validated settings."""


SINK_TYPES: Mapping[str, SinkType] = MappingProxyType(
    {
        "seq": SinkType(required_settings=("seq_url",), create=seq.create_seq_sink),
    }
)
"""Every available sink by name."""

__all__ = ["SINK_TYPES", "Sink", "SinkType"]
