"""Live output of a running run, fanned out to in-memory subscribers (the live log view).

Subscribers only see lines published after they subscribed; earlier lines come from the
run's log file. Each subscriber has a bounded queue: a subscriber that falls behind is
disconnected with :attr:`StreamEnd.OVERFLOW` instead of slowing the run or using
unbounded memory, and can catch up from the log file and subscribe again.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Literal

type Stream = Literal["stdout", "stderr"]

SUBSCRIBER_QUEUE_SIZE = 10_000
"""Lines buffered per subscriber before it is disconnected."""

DISPLAY_LINE_BYTES = 64 * 1024
"""Longer lines are shown and sent as events in pieces of at most this many bytes."""


@dataclass(frozen=True, slots=True)
class OutputLine:
    """One line of output; ``seq`` numbers the lines of a run from 1, ``timestamp`` is UTC."""

    seq: int
    stream: Stream
    text: str
    timestamp: datetime


class StreamEnd(Enum):
    """The last item a subscriber receives."""

    CLOSED = "closed"
    """The run ended."""
    OVERFLOW = "overflow"
    """The subscriber fell behind and was disconnected."""


type OutputItem = OutputLine | StreamEnd
type Subscription = asyncio.Queue[OutputItem]


class OutputBroker:
    """Fans out the lines of one run to any number of subscribers."""

    def __init__(self, *, queue_size: int = SUBSCRIBER_QUEUE_SIZE) -> None:
        self._queue_size = queue_size
        self._subscribers: set[Subscription] = set()
        self._seq = 0
        self._closed = False

    @property
    def closed(self) -> bool:
        """Whether the run has ended."""
        return self._closed

    @property
    def subscriber_count(self) -> int:
        """How many subscribers currently receive lines."""
        return len(self._subscribers)

    def subscribe(self) -> Subscription:
        """A queue that receives every following line, then a :class:`StreamEnd`.

        After the run has ended the queue holds only :attr:`StreamEnd.CLOSED`.
        """
        # One extra slot so the end marker always fits.
        queue: Subscription = asyncio.Queue(maxsize=self._queue_size + 1)
        if self._closed:
            queue.put_nowait(StreamEnd.CLOSED)
        else:
            self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: Subscription) -> None:
        """Stop delivering to ``queue``; unknown queues are ignored."""
        self._subscribers.discard(queue)

    def publish(self, stream: Stream, text: str, timestamp: datetime) -> OutputLine:
        """Number the line and hand it to every subscriber without waiting."""
        self._seq += 1
        line = OutputLine(self._seq, stream, text, timestamp)
        if self._closed:
            return line
        for queue in list(self._subscribers):
            if queue.qsize() >= self._queue_size:
                self._end(queue, StreamEnd.OVERFLOW)
            else:
                queue.put_nowait(line)
        return line

    def close(self) -> None:
        """End the stream for every subscriber; later calls do nothing."""
        if self._closed:
            return
        self._closed = True
        for queue in list(self._subscribers):
            self._end(queue, StreamEnd.CLOSED)

    def _end(self, queue: Subscription, end: StreamEnd) -> None:
        self._subscribers.discard(queue)
        queue.put_nowait(end)


def split_line(text: str, max_bytes: int = DISPLAY_LINE_BYTES) -> list[str]:
    """Split ``text`` into pieces of at most ``max_bytes`` UTF-8 bytes (at least 4).

    Pieces never split a character. Split only after masking, so no secret is cut in half.
    """
    raw = text.encode()
    if len(raw) <= max_bytes:
        return [text]
    pieces: list[str] = []
    start = 0
    while len(raw) - start > max_bytes:
        cut = start + max_bytes
        while raw[cut] & 0xC0 == 0x80:  # a continuation byte: move to the character start
            cut -= 1
        pieces.append(raw[start:cut].decode())
        start = cut
    pieces.append(raw[start:].decode())
    return pieces
