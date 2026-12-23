"""Tests for following a run's log: file first, then live lines without gaps or repeats."""

import asyncio
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from marten.logs import live as live_module
from marten.logs.live import KEEPALIVE, LiveLog, LogItem, follow_log
from marten.logs.writer import RunLogWriter, format_line
from marten.runner.output import OutputBroker, OutputLine, StreamEnd

NOW = datetime(2026, 12, 11, 10, 0, tzinfo=UTC)


def formatted(seq: int, text: str) -> str:
    return format_line(OutputLine(seq, "stdout", text, NOW))


class Run:
    """A broker and a writer fed the way the run service feeds them."""

    def __init__(self, path: Path, queue_size: int = 100) -> None:
        self.broker = OutputBroker(queue_size=queue_size)
        self.writer = RunLogWriter(path, flush_interval=60)
        self.live = LiveLog(self.broker, self.writer)

    async def emit(self, text: str) -> None:
        await self.writer.write(self.broker.publish("stdout", text, NOW))

    async def end(self) -> None:
        await self.writer.close()
        self.broker.close()


async def collect(items: AsyncGenerator[LogItem]) -> list[LogItem]:
    return [item async for item in items]


def lines_of(items: list[LogItem]) -> list[str]:
    return [line for item in items if isinstance(item, tuple) for line in item]


async def test_finished_run_yields_the_file_then_the_end(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    path.write_text("first\nsecond\n")
    assert await collect(follow_log(path, None)) == [("first", "second"), StreamEnd.CLOSED]
    assert await collect(follow_log(tmp_path / "missing.txt", None)) == [StreamEnd.CLOSED]


async def test_large_files_come_in_batches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live_module, "MAX_BATCH_BYTES", 20)
    path = tmp_path / "log.txt"
    path.write_text("".join(f"line {number}\n" for number in range(10)))
    items = await collect(follow_log(path, None))
    assert items[-1] is StreamEnd.CLOSED
    assert len(items) > 3
    assert lines_of(items) == [f"line {number}" for number in range(10)]


async def test_live_run_has_no_gaps_and_no_repeats(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    await run.emit("before subscribing")
    # A flush in progress makes the stream wait between subscribing and reading the file;
    # a line published meanwhile ends up both in the file and in the subscription.
    flushing = asyncio.ensure_future(run.writer.flush())
    await asyncio.sleep(0)
    stream = follow_log(run.writer.path, run.live, heartbeat=5)
    first = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0)
    assert run.broker.subscriber_count == 1
    assert not first.done()
    await run.emit("between subscribing and reading")
    await flushing
    assert await first == (
        formatted(1, "before subscribing"),
        formatted(2, "between subscribing and reading"),
    )
    await run.emit("live one")
    await run.emit("live two")
    await run.end()
    rest = await collect(stream)
    assert rest == [(formatted(3, "live one"), formatted(4, "live two")), StreamEnd.CLOSED]
    assert run.broker.subscriber_count == 0


async def test_lines_after_the_file_was_read_come_from_the_subscription(
    tmp_path: Path,
) -> None:
    run = Run(tmp_path / "log.txt")
    stream = follow_log(run.writer.path, run.live, heartbeat=5)
    # Subscribed and read the missing file; nothing yielded yet.
    waiting = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    await run.emit("one")
    assert await waiting == (formatted(1, "one"),)
    await run.end()
    assert await collect(stream) == [StreamEnd.CLOSED]


async def test_run_that_ended_meanwhile_yields_the_file_and_the_end(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    await run.emit("only line")
    await run.end()
    items = await collect(follow_log(run.writer.path, run.live))
    assert items == [(formatted(1, "only line"),), StreamEnd.CLOSED]


async def test_keepalive_after_a_quiet_period(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    stream = follow_log(run.writer.path, run.live, heartbeat=0.01)
    assert await anext(stream) is KEEPALIVE
    await run.end()
    items = await collect(stream)
    assert items[-1] is StreamEnd.CLOSED
    assert set(items[:-1]) <= {KEEPALIVE}


async def test_a_reader_that_falls_behind_gets_overflow(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt", queue_size=2)
    stream = follow_log(run.writer.path, run.live, heartbeat=5)
    waiting = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    for number in range(5):
        run.broker.publish("stdout", f"burst {number}", NOW)
    assert await waiting == (formatted(1, "burst 0"), formatted(2, "burst 1"))
    assert await collect(stream) == [StreamEnd.OVERFLOW]
    assert run.broker.subscriber_count == 0
    await run.end()


async def test_closing_the_stream_unsubscribes(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    await run.emit("hello")
    stream = follow_log(run.writer.path, run.live, heartbeat=5)
    assert await anext(stream) == (formatted(1, "hello"),)
    assert run.broker.subscriber_count == 1
    await stream.aclose()
    assert run.broker.subscriber_count == 0
    await run.end()


async def test_cancelling_a_waiting_stream_unsubscribes(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    stream = follow_log(run.writer.path, run.live, heartbeat=5)
    waiting = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    assert run.broker.subscriber_count == 1
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert run.broker.subscriber_count == 0
    await run.end()


async def test_a_waiting_stream_ends_when_stop_is_set(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    await run.emit("hello")
    stop = asyncio.Event()
    stream = follow_log(run.writer.path, run.live, heartbeat=5, stop=stop)
    assert await anext(stream) == (formatted(1, "hello"),)
    waiting = asyncio.ensure_future(collect(stream))
    await asyncio.sleep(0.05)
    stop.set()
    # No StreamEnd: the run has not ended, the browser reconnects to the next server.
    assert await asyncio.wait_for(waiting, 5) == []
    assert run.broker.subscriber_count == 0
    await run.emit("after stop")
    await run.end()


async def test_a_stream_opened_after_stop_sends_only_the_file(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    await run.emit("hello")
    stop = asyncio.Event()
    stop.set()
    items = await collect(follow_log(run.writer.path, run.live, heartbeat=5, stop=stop))
    assert items == [(formatted(1, "hello"),)]
    assert run.broker.subscriber_count == 0
    await run.end()


async def test_lines_that_arrive_before_stop_are_delivered(tmp_path: Path) -> None:
    run = Run(tmp_path / "log.txt")
    stop = asyncio.Event()
    stream = follow_log(run.writer.path, run.live, heartbeat=5, stop=stop)
    waiting = asyncio.ensure_future(anext(stream))
    await asyncio.sleep(0.05)
    await run.emit("line")
    assert await asyncio.wait_for(waiting, 5) == (formatted(1, "line"),)
    stop.set()
    assert await collect(stream) == []
    await run.end()
