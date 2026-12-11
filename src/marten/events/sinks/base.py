"""The interface every event sink implements."""

from collections.abc import Sequence
from typing import Protocol

from marten.events.model import Event


class SinkUnavailableError(Exception):
    """The target cannot take events now; the dispatcher keeps the batch and retries it.

    The message is written to the app log, so it must not contain secrets.
    """


class Sink(Protocol):
    """Delivers batches of events to one external system.

    The dispatcher calls ``send`` from one task per sink, never concurrently. ``send`` raises
    :class:`SinkUnavailableError` when the batch should be retried later (target unavailable)
    and returns normally when it was delivered or rejected for good. Any other exception
    drops the batch, because retrying the same events would fail the same way.
    """

    name: str

    async def send(self, batch: Sequence[Event]) -> None:
        """Convert ``batch`` to the target's format and send it."""
        ...

    async def aclose(self) -> None:
        """Release connections; called once at shutdown after the last ``send``."""
        ...
