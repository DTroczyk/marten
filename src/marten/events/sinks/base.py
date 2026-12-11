"""The interface every event sink implements."""

from collections.abc import Sequence
from typing import Protocol

from marten.events.model import Event


class Sink(Protocol):
    """Delivers batches of events to one external system.

    The dispatcher calls ``send`` from one task per sink, never concurrently. ``send`` raises
    when the batch should be retried later (target unavailable); it returns normally when the
    batch was delivered or was rejected for good and should be dropped.
    """

    name: str

    async def send(self, batch: Sequence[Event]) -> None:
        """Convert ``batch`` to the target's format and send it."""
        ...

    async def aclose(self) -> None:
        """Release connections; called once at shutdown after the last ``send``."""
        ...
