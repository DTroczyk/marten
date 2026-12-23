"""Following a run's log: the file first, then the lines of the active run (spec §3, §8)."""

import asyncio
from asyncio import FIRST_COMPLETED
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

from marten.logs.writer import RunLogWriter, format_line, load_log
from marten.runner.output import OutputBroker, OutputLine, StreamEnd, Subscription

HEARTBEAT_INTERVAL = 15.0
"""Seconds without lines after which :data:`KEEPALIVE` is yielded."""

MAX_BATCH_BYTES = 256 * 1024
"""Lines are yielded in batches of about this many bytes at most."""


class Keepalive(Enum):
    """Yielded when no line arrived for a while, so the reader can check its connection."""

    KEEPALIVE = "keepalive"


KEEPALIVE = Keepalive.KEEPALIVE

type LogBatch = tuple[str, ...]
"""Log lines in the log file's format, without line breaks."""

type LogItem = LogBatch | Keepalive | StreamEnd


@dataclass(frozen=True)
class LiveLog:
    """The live side of an active run's log: its output broker and its log writer."""

    broker: OutputBroker
    writer: RunLogWriter


def _batches(lines: list[str]) -> list[LogBatch]:
    """Group ``lines`` into batches of at most about :data:`MAX_BATCH_BYTES`."""
    batches: list[LogBatch] = []
    current: list[str] = []
    size = 0
    for line in lines:
        current.append(line)
        size += len(line) + 1
        if size >= MAX_BATCH_BYTES:
            batches.append(tuple(current))
            current, size = [], 0
    if current:
        batches.append(tuple(current))
    return batches


def _file_lines(text: str) -> list[str]:
    """The lines of a log file's text."""
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def _ready_lines(
    first: OutputLine, queue: Subscription
) -> tuple[list[OutputLine], StreamEnd | None]:
    """``first`` and the lines already waiting in ``queue``, and the end if it came too."""
    lines = [first]
    size = len(first.text)
    while size < MAX_BATCH_BYTES and not queue.empty():
        item = queue.get_nowait()
        if isinstance(item, StreamEnd):
            return lines, item
        lines.append(item)
        size += len(item.text)
    return lines, None


async def _next_item(
    queue: Subscription, stop: asyncio.Event, heartbeat: float
) -> OutputLine | StreamEnd | Keepalive | None:
    """The next item of ``queue``, :data:`KEEPALIVE` after ``heartbeat`` seconds without
    one, or ``None`` once ``stop`` is set."""
    if stop.is_set():
        return None
    item = asyncio.ensure_future(queue.get())
    stopped = asyncio.ensure_future(stop.wait())
    try:
        await asyncio.wait({item, stopped}, timeout=heartbeat, return_when=FIRST_COMPLETED)
    finally:
        item.cancel()
        stopped.cancel()
    if item.done() and not item.cancelled():
        return item.result()
    return None if stop.is_set() else KEEPALIVE


async def follow_log(
    path: Path,
    live: LiveLog | None,
    *,
    heartbeat: float = HEARTBEAT_INTERVAL,
    stop: asyncio.Event | None = None,
) -> AsyncGenerator[LogItem]:
    """The lines of a run's log, then the end of the run.

    For a run that has ended (``live`` is ``None``) this is the file followed by
    ``StreamEnd.CLOSED``; a file that cannot be read counts as empty. For an active run it
    subscribes to the broker before reading the file, then yields the live lines the file
    did not contain, so no line is missed or repeated. It yields :data:`KEEPALIVE` after
    ``heartbeat`` seconds without lines and ends with ``StreamEnd.CLOSED`` when the run
    ends, or ``StreamEnd.OVERFLOW`` when this reader fell behind and should start again.
    Once ``stop`` is set (the server is shutting down) it ends without a
    :class:`StreamEnd`, as the run has not ended. Closing the generator unsubscribes.
    """
    stop = stop if stop is not None else asyncio.Event()
    if live is None:
        text = await asyncio.to_thread(load_log, path)
        for batch in _batches(_file_lines(text or "")):
            yield batch
        yield StreamEnd.CLOSED
        return
    queue = live.broker.subscribe()
    try:
        text, written_seq = await live.writer.snapshot()
        for batch in _batches(_file_lines(text)):
            yield batch
        while True:
            item = await _next_item(queue, stop, heartbeat)
            if item is None:
                return
            if item is KEEPALIVE:
                yield KEEPALIVE
                continue
            if isinstance(item, StreamEnd):
                yield item
                return
            lines, end = _ready_lines(item, queue)
            new = tuple(format_line(line) for line in lines if line.seq > written_seq)
            if new:
                yield new
            if end is not None:
                yield end
                return
    finally:
        live.broker.unsubscribe(queue)
