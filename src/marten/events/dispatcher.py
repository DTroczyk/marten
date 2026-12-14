"""The event dispatcher between the app and the event sinks (spec §5).

``emit`` masks an event and appends it to every sink's bounded buffer without waiting.
One task per sink delivers the buffer in batches and retries with backoff while the sink
fails, so a slow or failing sink never delays the caller or the other sinks.
"""

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from itertools import islice

from marten.events.model import Event
from marten.events.sinks.base import Sink, SinkUnavailableError
from marten.events.throttle import ThrottledCounter
from marten.masking import Masker

logger = logging.getLogger(__name__)

BUFFER_SIZE = 10_000
"""Events kept per sink while it cannot keep up; the oldest are dropped beyond this."""

BATCH_SIZE = 500
INTERVAL = 1.0
"""Seconds between deliveries."""

MAX_BACKOFF = 30.0
"""Upper limit, in seconds, of the wait between retries of a failing sink."""

DROP_REPORT_INTERVAL = 60.0
"""Minimum seconds between two app log lines about dropped events of one sink."""

CLOSE_TIMEOUT = 5.0
"""Seconds to flush buffered events at shutdown."""


@dataclass(eq=False)
class _Channel:
    """A sink with its buffer, the batch being delivered and its counters."""

    sink: Sink
    buffer: deque[Event]
    overflow_reports: ThrottledCounter
    rejection_reports: ThrottledCounter
    pending: list[Event] = field(default_factory=list)
    overflowed: int = 0
    failing: bool = False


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
        batch_size: int = BATCH_SIZE,
        interval: float = INTERVAL,
        max_backoff: float = MAX_BACKOFF,
        drop_report_interval: float = DROP_REPORT_INTERVAL,
        close_timeout: float = CLOSE_TIMEOUT,
    ) -> None:
        self._channels = [
            _Channel(
                sink,
                deque(maxlen=buffer_size),
                ThrottledCounter(drop_report_interval),
                ThrottledCounter(drop_report_interval),
            )
            for sink in sinks
        ]
        self._masker = masker if masker is not None else Masker()
        self._batch_size = batch_size
        self._interval = interval
        self._max_backoff = max_backoff
        self._close_timeout = close_timeout
        self._stopping = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._closed = False

    @property
    def enabled(self) -> bool:
        """Whether any sink is configured."""
        return bool(self._channels)

    def emit(self, event: Event) -> None:
        """Queue ``event`` for every sink; never blocks and never raises."""
        if not self._channels or self._closed:
            return
        event = event.masked(self._masker)
        for channel in self._channels:
            if len(channel.buffer) == channel.buffer.maxlen:
                channel.overflowed += 1
            channel.buffer.append(event)

    def start(self) -> None:
        """Start one delivery task per sink."""
        if self._tasks or self._closed:
            return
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
                channel.pending = list(islice(channel.buffer, self._batch_size))
                for _ in channel.pending:
                    channel.buffer.popleft()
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
