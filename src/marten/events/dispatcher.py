"""The event dispatcher between the app and the event sinks (spec §5).

``emit`` masks an event and appends it to every sink's bounded buffer without waiting.
One task per sink delivers the buffer in batches and retries with backoff while the sink
fails, so a slow or failing sink never delays the caller or the other sinks.
"""

import asyncio
import contextlib
import logging
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field

from marten.events.model import Event
from marten.events.sinks.base import Sink, SinkUnavailableError
from marten.events.throttle import ThrottledCounter
from marten.masking import Masker

logger = logging.getLogger(__name__)

BUFFER_SIZE = 10_000
"""Events kept per sink while it cannot keep up; the oldest are dropped beyond this."""

BUFFER_BYTES = 64 * 1024 * 1024
"""Approximate size (see :func:`event_size`) of the events kept per sink; the oldest are
dropped beyond this. Output lines can be up to 1 MiB, so the count alone does not bound
the memory a sink that is down can hold."""

EVENT_OVERHEAD = 256
"""Size added to each event for the parts :func:`event_size` does not count: the object
itself, its timestamp and property names, numbers and the sink's framing."""

BATCH_SIZE = 500
"""Most events sent to a sink at once."""

BATCH_BYTES = 4 * 1024 * 1024
"""Approximate size (see :func:`event_size`) of the events sent to a sink at once. The batch
being sent is out of the buffer, so this roughly limits the memory held beyond
:data:`BUFFER_BYTES`."""

INTERVAL = 1.0
"""Seconds between deliveries."""

MAX_BACKOFF = 30.0
"""Upper limit, in seconds, of the wait between retries of a failing sink."""

DROP_REPORT_INTERVAL = 60.0
"""Minimum seconds between two app log lines about dropped events of one sink."""

CLOSE_TIMEOUT = 5.0
"""Seconds to flush buffered events at shutdown."""


def event_size(event: Event) -> int:
    """The approximate size of ``event`` for the buffer limit, in characters.

    Counts the length of the message template, the string property values and the
    exception, plus :data:`EVENT_OVERHEAD`. ``len`` of a string costs nothing and the
    result never changes for an event, so nothing is serialized on the way to the buffer.
    Most output is ASCII, where one character takes one byte both in memory and in the
    JSON a sink sends.
    """
    size = EVENT_OVERHEAD + len(event.message_template)
    if event.exception is not None:
        size += len(event.exception)
    for value in event.properties.values():
        if isinstance(value, str):
            size += len(value)
    return size


@dataclass(eq=False)
class _Channel:
    """A sink with its buffer, the batch being delivered and its counters."""

    sink: Sink
    overflow_reports: ThrottledCounter
    rejection_reports: ThrottledCounter
    buffer: deque[Event] = field(default_factory=deque)
    buffered_bytes: int = 0
    pending: list[Event] = field(default_factory=list)
    overflowed: int = 0
    failing: bool = False

    def append(self, event: Event, size: int, max_events: int, max_bytes: int) -> None:
        """Buffer ``event`` of ``size``, dropping and counting the oldest beyond the limits.

        The newest event is always kept, even if it alone is larger than ``max_bytes``.
        """
        self.buffer.append(event)
        self.buffered_bytes += size
        while len(self.buffer) > 1 and (
            len(self.buffer) > max_events or self.buffered_bytes > max_bytes
        ):
            self._popleft()
            self.overflowed += 1

    def take_batch(self, max_events: int, max_bytes: int) -> list[Event]:
        """Remove the oldest events up to both limits; at least one if any is buffered."""
        batch: list[Event] = []
        size = 0
        while self.buffer and len(batch) < max_events:
            event, event_bytes = self._popleft()
            if batch and size + event_bytes > max_bytes:
                self.buffer.appendleft(event)
                self.buffered_bytes += event_bytes
                break
            batch.append(event)
            size += event_bytes
        return batch

    def _popleft(self) -> tuple[Event, int]:
        """Remove the oldest buffered event; return it with its size.

        As a safeguard, the size total restarts at zero whenever the buffer is empty. The
        buffer is only changed on the loop thread (see :meth:`EventDispatcher.emit`), so
        correctness does not depend on this.
        """
        event = self.buffer.popleft()
        size = event_size(event)
        self.buffered_bytes = self.buffered_bytes - size if self.buffer else 0
        return event, size


class EventDispatcher:
    """Masks events and delivers them to sinks in the background.

    Call :meth:`start` inside the event loop and :meth:`aclose` at shutdown. Without sinks
    every method is a no-op.
    """

    def __init__(
        self,
        sinks: Sequence[Sink],
        masker: Masker | None = None,
        *,
        buffer_size: int = BUFFER_SIZE,
        buffer_bytes: int = BUFFER_BYTES,
        batch_size: int = BATCH_SIZE,
        batch_bytes: int = BATCH_BYTES,
        interval: float = INTERVAL,
        max_backoff: float = MAX_BACKOFF,
        drop_report_interval: float = DROP_REPORT_INTERVAL,
        close_timeout: float = CLOSE_TIMEOUT,
    ) -> None:
        self._channels = [
            _Channel(
                sink,
                ThrottledCounter(drop_report_interval),
                ThrottledCounter(drop_report_interval),
            )
            for sink in sinks
        ]
        self._buffer_size = buffer_size
        self._buffer_bytes = buffer_bytes
        self._masker = masker if masker is not None else Masker()
        self._batch_size = batch_size
        self._batch_bytes = batch_bytes
        self._interval = interval
        self._max_backoff = max_backoff
        self._close_timeout = close_timeout
        self._stopping = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: int | None = None

    @property
    def enabled(self) -> bool:
        """Whether any sink is configured."""
        return bool(self._channels)

    def emit(self, event: Event) -> None:
        """Queue ``event`` for every sink; never blocks and never raises.

        Safe to call from any thread once :meth:`start` has run: the event is masked in the
        caller, and from a thread other than the loop's it is handed to the loop with
        ``call_soon_threadsafe``, so the buffers are only touched on the loop thread. Such
        events wait in the loop's ready queue, and the buffer limits apply to them only once
        they reach the loop. An event emitted from another thread after the loop has closed
        is dropped. Before :meth:`start` the event is buffered directly; call it from one
        thread only then.
        """
        if not self._channels or self._closed:
            return
        event = event.masked(self._masker)
        size = event_size(event)
        loop = self._loop
        if loop is None or threading.get_ident() == self._loop_thread:
            self._buffer(event, size)
            return
        with contextlib.suppress(RuntimeError):  # the loop is closed; nothing would deliver it
            loop.call_soon_threadsafe(self._buffer, event, size)

    def _buffer(self, event: Event, size: int) -> None:
        """Append ``event`` of ``size`` to every sink's buffer.

        Not checked against ``_closed``: an event handed over just before :meth:`aclose`
        runs before the delivery tasks wake up for their final delivery, so it is flushed.
        """
        for channel in self._channels:
            channel.append(event, size, self._buffer_size, self._buffer_bytes)

    def start(self) -> None:
        """Start one delivery task per sink and remember the loop for :meth:`emit`."""
        if self._tasks or self._closed:
            return
        self._loop = asyncio.get_running_loop()
        self._loop_thread = threading.get_ident()
        for channel in self._channels:
            name = f"event-sink-{channel.sink.name}"
            self._tasks.append(asyncio.create_task(self._deliver_forever(channel), name=name))

    async def aclose(self) -> None:
        """Flush what the sinks accept within the close timeout, then close the sinks."""
        if self._closed:
            return
        self._closed = True
        self._stopping.set()
        if self._tasks:
            _, unfinished = await asyncio.wait(self._tasks, timeout=self._close_timeout)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        for channel in self._channels:
            lost = len(channel.pending) + len(channel.buffer)
            if lost:
                logger.warning(
                    "Event sink %s: %d event(s) not delivered at shutdown", channel.sink.name, lost
                )
            self._report_drops(channel, final=True)
            try:
                await channel.sink.aclose()
            except Exception:  # a broken sink must not stop the shutdown
                logger.warning("Event sink %s failed to close", channel.sink.name, exc_info=True)

    async def _deliver_forever(self, channel: _Channel) -> None:
        """Deliver ``channel`` every interval, backing off while the sink fails."""
        delay = self._interval
        while True:
            stopping = await self._wait(delay)
            if await self._deliver(channel):
                delay = self._interval
            else:
                delay = min(max(delay, self._interval) * 2, self._max_backoff)
            self._report_drops(channel)
            if stopping:
                return

    async def _wait(self, delay: float) -> bool:
        """Sleep ``delay`` seconds or until shutdown; return whether shutdown was requested."""
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._stopping.wait(), timeout=delay)
        return self._stopping.is_set()

    async def _deliver(self, channel: _Channel) -> bool:
        """Send batches until the buffer is empty; return ``False`` if the sink is unavailable."""
        while True:
            if not channel.pending:
                channel.pending = channel.take_batch(self._batch_size, self._batch_bytes)
            if not channel.pending:
                return True
            try:
                await channel.sink.send(channel.pending)
            except SinkUnavailableError as exc:
                if not channel.failing:
                    channel.failing = True
                    logger.warning(
                        "Event sink %s unavailable (%s); retrying with backoff",
                        channel.sink.name,
                        exc,
                    )
                return False
            except Exception as exc:  # sink errors never propagate
                # Retrying the same events would fail the same way, so they are dropped.
                self._report_rejection(channel, exc)
            else:
                if channel.failing:
                    channel.failing = False
                    logger.info("Event sink %s available again", channel.sink.name)
            channel.pending = []

    def _report_rejection(self, channel: _Channel, exc: Exception) -> None:
        """Count a batch the sink failed to send for good; log the count when it is due."""
        count = channel.rejection_reports.add(len(channel.pending))
        if count:
            logger.warning(
                "Event sink %s could not send %d event(s) (%s: %s); dropped them",
                channel.sink.name,
                count,
                type(exc).__name__,
                exc,
            )

    def _report_drops(self, channel: _Channel, *, final: bool = False) -> None:
        """Log dropped and rejected events, at most once per report interval unless ``final``."""
        overflow = channel.overflow_reports
        count = channel.overflowed and overflow.add(channel.overflowed)
        channel.overflowed = 0
        if final:
            count += overflow.take()
        if count:
            logger.warning(
                "Event sink %s: dropped %d event(s) because its buffer was full",
                channel.sink.name,
                count,
            )
        rejected = channel.rejection_reports.take() if final else 0
        if rejected:
            logger.warning(
                "Event sink %s: %d more event(s) could not be sent and were dropped",
                channel.sink.name,
                rejected,
            )
