"""Tests for the event dispatcher with fake sinks."""

import asyncio
import logging
import threading
from collections.abc import Callable
from typing import Any

import pytest

from marten.events.dispatcher import EVENT_OVERHEAD, EventDispatcher, event_size
from marten.events.model import Event, app_error, login_failed, run_output
from marten.masking import Masker
from tests.event_fakes import FakeSink

FAST: dict[str, Any] = {"interval": 0.01, "max_backoff": 0.04, "close_timeout": 0.5}


def event(number: int) -> Event:
    return login_failed(f"10.0.0.{number}")


def ips(events: list[Event]) -> list[object]:
    return [e.properties["ClientIp"] for e in events]


async def until(condition: Callable[[], bool]) -> None:
    """Wait up to about two seconds until ``condition`` holds, polling briefly."""
    for _ in range(400):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition not met in time")


async def test_events_are_delivered_in_batches_after_the_interval() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], interval=0.05)
    dispatcher.start()
    for number in range(3):
        dispatcher.emit(event(number))
    assert sink.batches == []
    await sink.delivered.wait()
    assert ips(sink.batches[0]) == ["10.0.0.0", "10.0.0.1", "10.0.0.2"]
    await dispatcher.aclose()
    assert sink.closed


async def test_batches_are_capped() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], batch_size=2, **FAST)
    for number in range(5):
        dispatcher.emit(event(number))
    dispatcher.start()
    await until(lambda: len(sink.events) == 5)
    assert [len(batch) for batch in sink.batches] == [2, 2, 1]
    await dispatcher.aclose()


async def test_full_buffer_drops_oldest_and_reports_the_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], buffer_size=3, **FAST)
    for number in range(5):
        dispatcher.emit(event(number))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        await until(lambda: len(sink.events) == 3)
        await dispatcher.aclose()
    assert ips(sink.events) == ["10.0.0.2", "10.0.0.3", "10.0.0.4"]
    drop_lines = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert drop_lines == ["Event sink fake: dropped 2 event(s) because its buffer was full"]


def output(number: int, line: str) -> Event:
    return run_output(
        script="demo", run_id=number, trigger="manual", target="local", line=line, stream="stdout"
    )


def test_event_size_counts_text_and_a_fixed_overhead() -> None:
    small = output(1, "")
    large = output(1, "x" * 1000)
    assert event_size(large) - event_size(small) == 1000
    # Template "{Line}", properties "Marten", "demo", "manual", "local" and the empty line.
    assert event_size(small) == EVENT_OVERHEAD + 6 + 6 + 4 + 6 + 5
    # Template "boom", exception "Traceback" and "Marten".
    assert event_size(app_error("boom", "Traceback")) == EVENT_OVERHEAD + 4 + 9 + 6


async def test_buffer_over_its_byte_limit_drops_oldest_and_reports_the_count(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink()
    line_size = event_size(output(0, "x" * 1000))
    dispatcher = EventDispatcher([sink], buffer_bytes=3 * line_size, **FAST)
    for number in range(5):
        dispatcher.emit(output(number, "x" * 1000))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        await until(lambda: len(sink.events) == 3)
        await dispatcher.aclose()
    assert [e.properties["RunId"] for e in sink.events] == [2, 3, 4]
    drop_lines = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert drop_lines == ["Event sink fake: dropped 2 event(s) because its buffer was full"]


async def test_byte_limit_frees_the_size_of_delivered_events() -> None:
    sink = FakeSink()
    line_size = event_size(output(0, "x" * 1000))
    dispatcher = EventDispatcher([sink], buffer_bytes=2 * line_size, **FAST)
    dispatcher.start()
    for number in range(2):
        dispatcher.emit(output(number, "x" * 1000))
    await until(lambda: len(sink.events) == 2)
    for number in range(2, 4):
        dispatcher.emit(output(number, "x" * 1000))
    await until(lambda: len(sink.events) == 4)
    await dispatcher.aclose()
    assert [e.properties["RunId"] for e in sink.events] == [0, 1, 2, 3]


async def test_batches_are_capped_by_size_but_take_at_least_one_event() -> None:
    sink = FakeSink()
    line_size = event_size(output(0, "x" * 1000))
    dispatcher = EventDispatcher([sink], batch_bytes=2 * line_size, **FAST)
    for number in range(3):
        dispatcher.emit(output(number, "x" * 1000))
    dispatcher.emit(output(3, "x" * 5000))
    dispatcher.emit(output(4, "x" * 1000))
    dispatcher.start()
    await until(lambda: len(sink.events) == 5)
    await dispatcher.aclose()
    assert [[e.properties["RunId"] for e in batch] for batch in sink.batches] == [
        [0, 1],
        [2],
        [3],
        [4],
    ]


async def test_a_pending_batch_does_not_count_against_the_buffer_limit(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink(fail_always=True)
    line_size = event_size(output(0, "x" * 1000))
    dispatcher = EventDispatcher(
        [sink], buffer_bytes=2 * line_size, batch_bytes=2 * line_size, **FAST
    )
    dispatcher.start()
    for number in range(2):
        dispatcher.emit(output(number, "x" * 1000))
    await until(lambda: sink.attempts >= 1)
    channel = dispatcher._channels[0]
    assert len(channel.pending) == 2
    assert channel.buffered_bytes == 0
    for number in range(2, 4):
        dispatcher.emit(output(number, "x" * 1000))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        await dispatcher.aclose()
    assert "dropped" not in caplog.text
    assert "4 event(s) not delivered at shutdown" in caplog.text


async def test_count_and_byte_limits_drop_together(caplog: pytest.LogCaptureFixture) -> None:
    sink = FakeSink()
    small_size = event_size(output(0, ""))
    big_size = event_size(output(0, "x" * 1000))
    dispatcher = EventDispatcher([sink], buffer_size=3, buffer_bytes=big_size + small_size, **FAST)
    for number in range(4):
        dispatcher.emit(output(number, ""))
    dispatcher.emit(output(4, "x" * 1000))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        await until(lambda: len(sink.events) == 2)
        await dispatcher.aclose()
    # The count limit dropped 0 and 1, then the byte limit dropped 2.
    assert [e.properties["RunId"] for e in sink.events] == [3, 4]
    drop_lines = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert drop_lines == ["Event sink fake: dropped 3 event(s) because its buffer was full"]


async def test_buffered_size_restarts_at_zero_when_the_buffer_empties() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], **FAST)
    dispatcher.emit(output(1, "line"))
    channel = dispatcher._channels[0]
    channel.buffered_bytes += 12345  # simulate a drifted total
    dispatcher.start()
    await until(lambda: len(sink.events) == 1)
    assert channel.buffered_bytes == 0
    await dispatcher.aclose()


async def test_an_event_larger_than_the_byte_limit_replaces_the_buffer() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], buffer_bytes=EVENT_OVERHEAD, **FAST)
    dispatcher.emit(output(1, "small"))
    dispatcher.emit(output(2, "x" * 1000))
    dispatcher.start()
    await until(lambda: len(sink.events) == 1)
    await dispatcher.aclose()
    assert [e.properties["RunId"] for e in sink.events] == [2]


async def test_byte_limit_counts_masked_text(caplog: pytest.LogCaptureFixture) -> None:
    sink = FakeSink()
    secret = "s" * 1000
    limit = 2 * event_size(output(0, "***"))
    dispatcher = EventDispatcher([sink], Masker([secret]), buffer_bytes=limit, **FAST)
    for number in range(2):
        dispatcher.emit(output(number, secret))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        await until(lambda: len(sink.events) == 2)
        await dispatcher.aclose()
    assert "dropped" not in caplog.text


async def test_drop_reports_are_rate_limited(caplog: pytest.LogCaptureFixture) -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], buffer_size=1, drop_report_interval=60, **FAST)
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        dispatcher.emit(event(1))
        dispatcher.emit(event(2))
        await until(lambda: len(sink.events) == 1)
        dispatcher.emit(event(3))
        dispatcher.emit(event(4))
        await until(lambda: len(sink.events) == 2)
        drops = [r for r in caplog.records if "dropped" in r.getMessage()]
        assert len(drops) == 1
        await dispatcher.aclose()
    final = [r.getMessage() for r in caplog.records if "dropped" in r.getMessage()]
    assert final[-1] == "Event sink fake: dropped 1 event(s) because its buffer was full"


async def test_failed_batch_is_retried_with_backoff_then_delivered(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink(failures=2)
    dispatcher = EventDispatcher([sink], **FAST)
    with caplog.at_level(logging.INFO, logger="marten.events"):
        dispatcher.start()
        dispatcher.emit(event(1))
        await sink.delivered.wait()
        await dispatcher.aclose()
    assert sink.attempts == 3
    assert ips(sink.events) == ["10.0.0.1"]
    messages = [r.getMessage() for r in caplog.records]
    unavailable = [m for m in messages if "unavailable" in m]
    assert unavailable == ["Event sink fake unavailable (sink unavailable); retrying with backoff"]
    assert "Event sink fake available again" in messages


async def test_backoff_grows_up_to_the_limit() -> None:
    sink = FakeSink(fail_always=True)
    dispatcher = EventDispatcher([sink], interval=0.01, max_backoff=0.02, close_timeout=0.5)
    delays: list[float] = []
    original_wait = dispatcher._wait

    async def recording_wait(delay: float) -> bool:
        delays.append(delay)
        return await original_wait(delay)

    dispatcher._wait = recording_wait  # type: ignore[method-assign]  # observe the delays
    dispatcher.emit(event(1))
    dispatcher.start()
    await until(lambda: len(delays) >= 4)
    await dispatcher.aclose()
    assert delays[:4] == [0.01, 0.02, 0.02, 0.02]


async def test_failing_sink_does_not_affect_others(caplog: pytest.LogCaptureFixture) -> None:
    broken = FakeSink("broken", fail_always=True)
    healthy = FakeSink("healthy")
    dispatcher = EventDispatcher([broken, healthy], **FAST)
    dispatcher.start()
    dispatcher.emit(event(1))
    await healthy.delivered.wait()
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        await dispatcher.aclose()
    assert ips(healthy.events) == ["10.0.0.1"]
    assert broken.events == []
    assert broken.closed
    assert "Event sink broken: 1 event(s) not delivered at shutdown" in caplog.text


async def test_slow_sink_blocks_neither_emit_nor_other_sinks() -> None:
    slow = FakeSink("slow")
    slow.release.clear()
    fast = FakeSink("fast")
    dispatcher = EventDispatcher([slow, fast], **FAST)
    dispatcher.start()
    dispatcher.emit(event(1))
    await fast.delivered.wait()
    dispatcher.emit(event(2))
    await until(lambda: len(fast.events) == 2)
    assert slow.events == []
    slow.release.set()
    await until(lambda: len(slow.events) == 2)
    await dispatcher.aclose()


async def test_hanging_sink_is_cancelled_at_close_timeout() -> None:
    hanging = FakeSink("hanging")
    hanging.release.clear()
    dispatcher = EventDispatcher([hanging], **{**FAST, "close_timeout": 0.05})
    dispatcher.start()
    dispatcher.emit(event(1))
    await until(lambda: hanging.attempts == 1)
    async with asyncio.timeout(1):
        await dispatcher.aclose()
    assert hanging.closed


async def test_close_flushes_buffered_events() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], interval=60)
    dispatcher.start()
    dispatcher.emit(event(1))
    dispatcher.emit(event(2))
    async with asyncio.timeout(1):
        await dispatcher.aclose()
    assert ips(sink.events) == ["10.0.0.1", "10.0.0.2"]


async def test_events_after_close_are_ignored() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], **FAST)
    dispatcher.start()
    await dispatcher.aclose()
    await dispatcher.aclose()
    dispatcher.emit(event(1))
    dispatcher.start()
    assert sink.events == []


async def test_close_survives_a_sink_that_fails_to_close(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink()

    async def broken_close() -> None:
        raise OSError

    sink.aclose = broken_close  # type: ignore[method-assign]  # simulate a failing sink
    dispatcher = EventDispatcher([sink], **FAST)
    dispatcher.start()
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        await dispatcher.aclose()
    assert "Event sink fake failed to close" in caplog.text


async def test_events_are_masked_before_sinks_see_them() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], Masker(["10.0.0.1"]), **FAST)
    dispatcher.start()
    dispatcher.emit(event(1))
    await dispatcher.aclose()
    assert ips(sink.events) == ["***"]


async def test_without_sinks_nothing_happens() -> None:
    dispatcher = EventDispatcher([])
    assert not dispatcher.enabled
    dispatcher.start()
    dispatcher.emit(event(1))
    assert dispatcher._tasks == []
    await dispatcher.aclose()


async def test_other_sink_errors_drop_the_batch_and_are_logged_throttled(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sink = FakeSink(crashes=2)
    dispatcher = EventDispatcher([sink], batch_size=1, **FAST)
    for number in range(3):
        dispatcher.emit(event(number))
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        await sink.delivered.wait()
        await dispatcher.aclose()
    assert ips(sink.events) == ["10.0.0.2"]
    assert sink.attempts == 3
    messages = [r.getMessage() for r in caplog.records]
    assert "Event sink fake could not send 1 event(s) (ValueError: bad event); dropped them" in (
        messages
    )
    assert "Event sink fake: 1 more event(s) could not be sent and were dropped" in messages
    assert not any("unavailable" in m for m in messages)


async def test_emits_from_a_worker_thread_are_buffered_on_the_loop_thread_in_order() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], **FAST)
    dispatcher.start()
    channel = dispatcher._channels[0]
    appending_threads: set[int] = set()
    original_append = channel.append

    def recording_append(event: Event, size: int, max_events: int, max_bytes: int) -> None:
        appending_threads.add(threading.get_ident())
        original_append(event, size, max_events, max_bytes)

    channel.append = recording_append  # type: ignore[method-assign]  # observe the thread

    def emit_from_worker() -> None:
        for number in range(50):
            dispatcher.emit(event(number))

    await asyncio.to_thread(emit_from_worker)
    dispatcher.emit(event(50))
    await until(lambda: len(sink.events) == 51)
    await dispatcher.aclose()
    assert appending_threads == {threading.get_ident()}
    assert ips(sink.events) == [f"10.0.0.{number}" for number in range(51)]


async def test_emit_from_a_thread_right_before_close_is_flushed() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], interval=60)
    dispatcher.start()
    await asyncio.sleep(0)
    thread = threading.Thread(target=dispatcher.emit, args=(event(1),))
    thread.start()
    thread.join()  # blocks the loop, so the handed-over event is still waiting to be buffered
    async with asyncio.timeout(1):
        await dispatcher.aclose()
    assert ips(sink.events) == ["10.0.0.1"]


async def test_emits_from_a_worker_thread_are_masked() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], Masker(["10.0.0.1"]), **FAST)
    dispatcher.start()
    await asyncio.to_thread(dispatcher.emit, event(1))
    await dispatcher.aclose()
    assert ips(sink.events) == ["***"]


async def test_emits_on_the_loop_thread_are_buffered_at_once() -> None:
    dispatcher = EventDispatcher([FakeSink()], **FAST)
    dispatcher.start()
    dispatcher.emit(event(1))
    assert len(dispatcher._channels[0].buffer) == 1
    await dispatcher.aclose()


def test_emit_from_another_thread_after_the_loop_closed_is_dropped_without_raising() -> None:
    dispatcher = EventDispatcher([FakeSink()], **FAST)

    async def start() -> None:
        dispatcher.start()

    # asyncio.run cancels the delivery tasks and closes the loop; aclose() is never called.
    asyncio.run(start())
    errors: list[Exception] = []

    def emit_from_thread() -> None:
        try:
            dispatcher.emit(event(1))
        except Exception as exc:  # collected for the assertion below
            errors.append(exc)

    thread = threading.Thread(target=emit_from_thread)
    thread.start()
    thread.join()
    assert errors == []
    assert len(dispatcher._channels[0].buffer) == 0


async def test_secret_with_braces_is_masked_in_app_error_templates() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], Masker(["s3cr{et}KEY"]), **FAST)
    dispatcher.start()
    dispatcher.emit(app_error("token s3cr{et}KEY rejected", "Error: s3cr{et}KEY"))
    await dispatcher.aclose()
    (masked,) = sink.events
    assert masked.message_template == "token *** rejected"
    assert masked.exception == "Error: ***"
