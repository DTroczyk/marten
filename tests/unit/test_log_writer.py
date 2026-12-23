"""Tests for run log files: line format, buffering, size cap and safe file handling."""

import asyncio
import logging
import threading
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from marten.logs import writer as writer_module
from marten.logs.writer import (
    TRUNCATION_MARKER,
    LogLine,
    RunLogWriter,
    compact_log,
    format_line,
    load_log,
    parse_line,
    read_log,
)
from marten.runner.output import OutputLine, Stream

NOW = datetime(2026, 12, 11, 10, 0, 0, 123456, tzinfo=UTC)


def line(seq: int, text: str, stream: Stream = "stdout") -> OutputLine:
    return OutputLine(seq, stream, text, NOW)


def test_lines_have_a_utc_millisecond_timestamp_and_a_stream_marker() -> None:
    assert format_line(line(1, "hello")) == "2026-12-11T10:00:00.123Z out | hello"
    assert format_line(line(2, "oops", "stderr")) == "2026-12-11T10:00:00.123Z err | oops"
    warsaw = NOW.astimezone(timezone(timedelta(hours=1)))
    assert format_line(OutputLine(3, "stdout", "", warsaw)) == "2026-12-11T10:00:00.123Z out | "


def test_parsed_lines_give_back_the_time_stream_and_text() -> None:
    at = NOW.replace(microsecond=123000)
    assert parse_line(format_line(line(1, "a | b"))) == LogLine(at, False, "a | b")
    assert parse_line(format_line(line(2, "oops", "stderr"))) == LogLine(at, True, "oops")
    assert parse_line(format_line(line(3, ""))) == LogLine(at, False, "")


@pytest.mark.parametrize(
    "text",
    [TRUNCATION_MARKER, "", "plain text", "2026-13-45T99:00:00.000Z out | bad date"],
)
def test_lines_in_another_form_are_text_without_a_time(text: str) -> None:
    assert parse_line(text) == LogLine(None, False, text)


async def test_lines_are_buffered_until_the_flush_interval(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "demo" / "1" / "log.txt"
    writer = RunLogWriter(path, flush_interval=0.05)
    await writer.write(line(1, "first"))
    await writer.write(line(2, "second", "stderr"))
    assert not path.exists()
    assert writer.written_seq == 0
    # written_seq is updated only after the flush thread has returned; the file appears earlier.
    for _ in range(500):
        if writer.written_seq == 2:
            break
        await asyncio.sleep(0.01)
    assert writer.written_seq == 2
    assert read_log(path) == (
        "2026-12-11T10:00:00.123Z out | first\n2026-12-11T10:00:00.123Z err | second\n"
    )
    await writer.close()


async def test_a_full_buffer_is_written_at_once(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    writer = RunLogWriter(path, flush_interval=60, max_buffer_bytes=100)
    await writer.write(line(1, "short"))
    assert not path.exists()
    await writer.write(line(2, "x" * 100))
    assert read_log(path).count("\n") == 2
    assert writer.written_seq == 2
    await writer.close()


async def test_close_writes_the_rest_and_creates_an_empty_log(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    writer = RunLogWriter(path, flush_interval=60)
    await writer.write(line(1, "last words"))
    await writer.close()
    await writer.close()
    await writer.write(line(2, "after close"))
    assert read_log(path) == "2026-12-11T10:00:00.123Z out | last words\n"

    empty = tmp_path / "empty" / "log.txt"
    await RunLogWriter(empty).close()
    assert empty.read_bytes() == b""


async def test_snapshot_flushes_and_reports_the_last_line(tmp_path: Path) -> None:
    writer = RunLogWriter(tmp_path / "log.txt", flush_interval=60)
    assert await writer.snapshot() == ("", 0)
    await writer.write(line(1, "one"))
    await writer.write(line(2, "two"))
    text, seq = await writer.snapshot()
    assert text.splitlines() == [format_line(line(1, "one")), format_line(line(2, "two"))]
    assert seq == 2
    await writer.close()


def test_compacting_keeps_the_last_bytes_from_a_line_boundary(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    lines = [f"line {number:04d}" for number in range(1000)]
    path.write_text("".join(f"{text}\n" for text in lines))
    size = compact_log(path, keep_bytes=105)
    kept = path.read_text().split("\n")
    assert kept[0] == TRUNCATION_MARKER
    # 105 bytes hold 10 whole lines of 10 bytes and the end of the line before them.
    assert kept[1:] == [*lines[-10:], ""]
    assert size == path.stat().st_size
    assert not (tmp_path / ".log.txt.tmp").exists()


def test_compacting_at_an_exact_line_boundary_keeps_the_whole_first_line(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    path.write_text("aaaa\nbbbb\ncccc\n")
    compact_log(path, keep_bytes=10)
    assert path.read_text() == f"{TRUNCATION_MARKER}\nbbbb\ncccc\n"


def test_compacting_twice_keeps_one_marker_and_small_logs_alone(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    path.write_text("".join(f"{number:09d}\n" for number in range(100)))
    compact_log(path, keep_bytes=50)
    with path.open("a") as stream:
        stream.write("".join(f"{number:09d}\n" for number in range(100, 110)))
    compact_log(path, keep_bytes=50)
    text = path.read_text()
    assert text.count(TRUNCATION_MARKER) == 1
    assert text.endswith("000000109\n")
    assert compact_log(path, keep_bytes=10_000) == len(text)
    assert path.read_text() == text


def test_a_single_line_longer_than_the_limit_is_cut(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    path.write_text("x" * 100)
    compact_log(path, keep_bytes=10)
    assert path.read_text() == f"{TRUNCATION_MARKER}\n{'x' * 10}"


async def test_a_growing_log_is_compacted_during_the_run_and_at_the_end(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    writer = RunLogWriter(
        path, flush_interval=60, max_buffer_bytes=1, keep_bytes=200, compact_bytes=400
    )
    texts = [f"line {number:03d}" for number in range(40)]
    for seq, text in enumerate(texts, start=1):
        await writer.write(line(seq, text))
        assert path.stat().st_size <= 400
    await writer.close()
    content = path.read_text()
    assert len(content.encode()) <= 200 + len(TRUNCATION_MARKER) + 1
    assert content.startswith(f"{TRUNCATION_MARKER}\n")
    kept = content.splitlines()[1:]
    assert kept == [format_line(line(1, text)) for text in texts[-len(kept) :]]


async def test_symbolic_links_are_never_followed(tmp_path: Path) -> None:
    secret = tmp_path / "secrets.env"
    secret.write_text("TOKEN=do-not-show\n")
    link = tmp_path / "log.txt"
    link.symlink_to(secret)
    with pytest.raises(OSError, match="Too many levels of symbolic links"):
        read_log(link)
    writer = RunLogWriter(link, flush_interval=60)
    await writer.write(line(1, "appended?"))
    await writer.close()
    assert secret.read_text() == "TOKEN=do-not-show\n"


async def test_write_errors_are_logged_once_and_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    writer = RunLogWriter(blocker / "log.txt", flush_interval=60, max_buffer_bytes=1)
    with caplog.at_level(logging.WARNING, logger=writer_module.__name__):
        await writer.write(line(1, "lost"))
        await writer.write(line(2, "lost too"))
        await writer.close()
    assert writer.written_seq == 2
    messages = [record.getMessage() for record in caplog.records]
    assert messages == [f"Cannot write the run log {blocker / 'log.txt'}"]
    assert "lost" not in caplog.text


def test_a_missing_log_reads_as_empty(tmp_path: Path) -> None:
    assert read_log(tmp_path / "missing.txt") == ""


def test_invalid_utf8_is_replaced(tmp_path: Path) -> None:
    path = tmp_path / "log.txt"
    path.write_bytes(b"ok \xff\n")
    assert read_log(path) == "ok �\n"


async def test_close_waits_for_a_write_in_progress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    append = writer_module._append
    started = threading.Event()

    def slow_append(path: Path, data: bytes) -> int:
        started.set()
        time.sleep(0.2)
        return append(path, data)

    monkeypatch.setattr(writer_module, "_append", slow_append)
    path = tmp_path / "log.txt"
    writer = RunLogWriter(path, flush_interval=0.01)
    await writer.write(line(1, "first"))
    assert await asyncio.to_thread(started.wait, 5)
    # The flusher is cancelled while its thread is still appending "first".
    await writer.write(line(2, "second"))
    await writer.close()
    assert read_log(path).splitlines() == [
        format_line(line(1, "first")),
        format_line(line(2, "second")),
    ]
    assert writer.written_seq == 2


async def test_a_cancelled_compaction_never_overlaps_the_next_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    compact = writer_module.compact_log
    started = threading.Event()
    guard = threading.Lock()
    running: list[int] = [0]
    most_at_once: list[int] = [0]

    def slow_compact(path: Path, keep_bytes: int) -> int:
        with guard:
            running[0] += 1
            most_at_once[0] = max(most_at_once[0], running[0])
        started.set()
        time.sleep(0.2)
        try:
            return compact(path, keep_bytes)
        finally:
            with guard:
                running[0] -= 1

    monkeypatch.setattr(writer_module, "compact_log", slow_compact)
    path = tmp_path / "log.txt"
    writer = RunLogWriter(
        path, flush_interval=60, max_buffer_bytes=1, keep_bytes=100, compact_bytes=200
    )

    async def produce() -> None:
        for seq in range(1, 50):
            await writer.write(line(seq, f"line {seq:03d}"))

    task = asyncio.create_task(produce())
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await writer.write(line(100, "final"))
    await writer.close()

    assert most_at_once[0] == 1
    lines = read_log(path).splitlines()
    assert lines[0] == TRUNCATION_MARKER
    assert lines[-1] == format_line(line(100, "final"))
    texts = [text.partition(" | ")[2] for text in lines[1:-1]]
    assert texts == sorted(texts)
    assert all(text.startswith("line ") for text in texts)
    assert not (tmp_path / ".log.txt.tmp").exists()


def test_load_log_reports_unreadable_files_as_none(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    link = tmp_path / "log.txt"
    link.symlink_to(tmp_path / "target.txt")
    (tmp_path / "target.txt").write_text("hidden\n")
    with caplog.at_level(logging.WARNING, logger=writer_module.__name__):
        assert load_log(link) is None
    assert f"Cannot read the run log {link}" in caplog.text
    assert load_log(tmp_path / "missing.txt") == ""


async def test_log_files_are_readable_only_by_their_owner(tmp_path: Path) -> None:
    path = tmp_path / "runs" / "demo" / "1" / "log.txt"
    writer = RunLogWriter(path, flush_interval=0.05)
    await writer.write(line(1, "private"))
    await writer.close()
    assert path.stat().st_mode & 0o077 == 0


async def test_a_cancelled_close_still_finishes_and_a_second_close_waits_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    append = writer_module._append
    started = threading.Event()

    def slow_append(path: Path, data: bytes) -> int:
        started.set()
        time.sleep(0.2)
        return append(path, data)

    monkeypatch.setattr(writer_module, "_append", slow_append)
    path = tmp_path / "log.txt"
    writer = RunLogWriter(path, flush_interval=60)
    await writer.write(line(1, "last words"))
    first = asyncio.ensure_future(writer.close())
    assert await asyncio.to_thread(started.wait, 5)
    # A shutdown cancels the run task while it closes its log.
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    await writer.close()
    assert read_log(path).splitlines() == [format_line(line(1, "last words"))]
    assert writer.written_seq == 1
