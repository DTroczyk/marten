"""Tests for the live output broker and the line reader."""

import asyncio
from datetime import UTC, datetime

from marten.runner.lines import read_lines
from marten.runner.output import OutputBroker, OutputLine, Stream, StreamEnd, split_line

NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def drain(queue: asyncio.Queue[OutputLine | StreamEnd]) -> list[OutputLine | StreamEnd]:
    items = []
    while not queue.empty():
        items.append(queue.get_nowait())
    return items


def test_subscribers_get_following_lines_then_closed() -> None:
    broker = OutputBroker()
    early = broker.subscribe()
    broker.publish("stdout", "one", NOW)
    late = broker.subscribe()
    broker.publish("stderr", "two", NOW)
    broker.close()
    broker.close()
    assert broker.closed
    assert drain(early) == [
        OutputLine(1, "stdout", "one", NOW),
        OutputLine(2, "stderr", "two", NOW),
        StreamEnd.CLOSED,
    ]
    assert drain(late) == [OutputLine(2, "stderr", "two", NOW), StreamEnd.CLOSED]


def test_subscribing_after_close_gets_closed_at_once() -> None:
    broker = OutputBroker()
    broker.close()
    broker.publish("stdout", "ignored", NOW)
    assert drain(broker.subscribe()) == [StreamEnd.CLOSED]


def test_unsubscribed_queues_get_nothing_more() -> None:
    broker = OutputBroker()
    queue = broker.subscribe()
    broker.unsubscribe(queue)
    broker.unsubscribe(queue)
    broker.publish("stdout", "one", NOW)
    broker.close()
    assert drain(queue) == []


def test_slow_subscriber_is_disconnected_with_overflow() -> None:
    broker = OutputBroker(queue_size=2)
    slow = broker.subscribe()
    fast = broker.subscribe()
    for number in range(3):
        broker.publish("stdout", str(number), NOW)
        drain(fast)
    broker.publish("stdout", "after", NOW)
    assert drain(slow) == [
        OutputLine(1, "stdout", "0", NOW),
        OutputLine(2, "stdout", "1", NOW),
        StreamEnd.OVERFLOW,
    ]
    broker.close()
    assert drain(fast) == [OutputLine(4, "stdout", "after", NOW), StreamEnd.CLOSED]


def test_short_lines_are_not_split() -> None:
    assert split_line("short", 10) == ["short"]


def test_display_split_keeps_utf8_characters_whole() -> None:
    text = "ab" + "ż" * 5  # 2 + 10 bytes
    pieces = split_line(text, 5)
    assert pieces == ["abż", "żż", "żż"]
    assert "".join(pieces) == text


async def read_all(data: bytes, max_line_bytes: int, chunks: int = 1) -> list[str]:
    reader = asyncio.StreamReader()
    size = max(1, len(data) // chunks)
    for start in range(0, len(data), size):
        reader.feed_data(data[start : start + size])
    reader.feed_eof()
    lines: list[str] = []

    async def collect(stream: Stream, text: str) -> None:
        lines.append(text)

    await read_lines(reader, "stdout", collect, max_line_bytes=max_line_bytes)
    return lines


async def test_lines_are_split_on_newlines_and_carriage_returns_dropped() -> None:
    assert await read_all(b"a\r\nb\n\nlast", 100) == ["a", "b", "", "last"]


async def test_long_lines_are_split_into_bounded_pieces() -> None:
    lines = await read_all(b"x" * 25 + b"\nyy\n", 10, chunks=4)
    assert lines == ["x" * 10, "x" * 10, "x" * 5, "yy"]


async def test_a_line_of_exactly_the_limit_is_one_line() -> None:
    assert await read_all(b"x" * 10 + b"\n", 10) == ["x" * 10]


async def test_pieces_never_split_a_utf8_character() -> None:
    text = "ż" * 10  # two bytes each
    lines = await read_all(text.encode() + b"\n", 5)
    assert lines == ["żż", "żż", "żż", "żż", "żż"]
    assert "".join(lines) == text


async def test_invalid_utf8_is_replaced() -> None:
    assert await read_all(b"\xff\xfeok\n", 100) == ["��ok"]


async def test_continuation_bytes_only_are_cut_at_the_limit() -> None:
    lines = await read_all(b"\x80" * 6, 3)
    assert lines == ["�" * 3, "�" * 3]


def test_subscriber_holding_too_much_text_is_disconnected_with_overflow() -> None:
    broker = OutputBroker(queue_size=100, queue_chars=10)
    queue = broker.subscribe()
    broker.publish("stdout", "12345", NOW)
    broker.publish("stdout", "67890", NOW)
    assert queue.queued_chars == 10
    broker.publish("stdout", "x", NOW)
    assert broker.subscriber_count == 0
    items = drain(queue)
    assert items[-1] is StreamEnd.OVERFLOW
    assert [item.text for item in items if isinstance(item, OutputLine)] == ["12345", "67890"]
    assert queue.queued_chars == 0


def test_reading_lines_frees_room_for_more_text() -> None:
    broker = OutputBroker(queue_size=100, queue_chars=10)
    queue = broker.subscribe()
    for _ in range(5):
        broker.publish("stdout", "12345", NOW)
        broker.publish("stdout", "67890", NOW)
        assert len(drain(queue)) == 2
    assert broker.subscriber_count == 1
