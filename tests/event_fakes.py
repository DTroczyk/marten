"""A configurable in-memory event sink for tests."""

import asyncio
from collections.abc import Sequence

from marten.events.dispatcher import EventDispatcher
from marten.events.model import Event
from marten.events.sinks.base import SinkUnavailableError


class FakeSink:
    """Records delivered batches; can fail a number of times or block until released."""

    def __init__(
        self, name: str = "fake", *, failures: int = 0, fail_always: bool = False, crashes: int = 0
    ) -> None:
        self.name = name
        self.batches: list[list[Event]] = []
        self.attempts = 0
        self.closed = False
        self.failures = failures
        self.fail_always = fail_always
        self.crashes = crashes
        self.release = asyncio.Event()
        self.release.set()
        self.delivered = asyncio.Event()

    @property
    def events(self) -> list[Event]:
        return [event for batch in self.batches for event in batch]

    async def send(self, batch: Sequence[Event]) -> None:
        self.attempts += 1
        await self.release.wait()
        if self.crashes > 0:
            self.crashes -= 1
            msg = "bad event"
            raise ValueError(msg)
        if self.fail_always or self.failures > 0:
            self.failures -= 1
            msg = "sink unavailable"
            raise SinkUnavailableError(msg)
        self.batches.append(list(batch))
        self.delivered.set()

    async def aclose(self) -> None:
        self.closed = True


class RecordingDispatcher(EventDispatcher):
    """A dispatcher without sinks that keeps every emitted event in ``events``."""

    def __init__(self) -> None:
        super().__init__([])
        self.events: list[Event] = []

    def emit(self, event: Event) -> None:
        self.events.append(event)
