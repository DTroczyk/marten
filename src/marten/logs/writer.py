"""Writing a run's output to its log file (spec §5).

One line per output line: ``2026-12-11T10:00:00.123Z out | text`` (UTC, milliseconds,
``out`` or ``err``). Lines reach the writer already masked by the run service. File I/O runs
in worker threads, never on the event loop. A file that grows past :data:`COMPACT_BYTES`
during a run, or is larger than :data:`KEEP_BYTES` when the run ends, keeps only its last
:data:`KEEP_BYTES`, starting at a line boundary after :data:`TRUNCATION_MARKER`.

Files are opened without following a symbolic link in their last path component: replacing
``log.txt`` with a link cannot redirect the log into another file or show one in the UI. This
is a safeguard, not isolation: scripts run as the same user and can still change the folders
above the log (spec §7, scripts are trusted code).

A write or compaction that has started in a thread always finishes before the next one
starts, even when the task waiting for it is cancelled, so lines stay in order and two
compactions never overlap.
"""

import asyncio
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from marten.runner.output import OutputLine

FLUSH_INTERVAL = 0.5
"""Seconds between writes of buffered lines."""

MAX_BUFFER_BYTES = 256 * 1024
"""Buffered lines are written at once when they reach this size."""

KEEP_BYTES = 5 * 1024 * 1024
"""A log keeps at most its last 5 MB when compacted."""

COMPACT_BYTES = 10 * 1024 * 1024
"""A log is compacted during the run when it grows past this size."""

TRUNCATION_MARKER = "[log truncated: earlier output removed]"
"""First line of a compacted log."""

_STREAM_MARKERS = {"stdout": "out", "stderr": "err"}

logger = logging.getLogger(__name__)


def format_line(line: OutputLine) -> str:
    """The log file form of ``line``, without the line break."""
    timestamp = line.timestamp.astimezone(UTC).isoformat(timespec="milliseconds")
    return f"{timestamp.removesuffix('+00:00')}Z {_STREAM_MARKERS[line.stream]} | {line.text}"


@dataclass(frozen=True)
class LogLine:
    """A line of a log file read back: when it was written, its stream and its text.

    ``timestamp`` is ``None`` for a line that is not in the log file form, such as
    :data:`TRUNCATION_MARKER`; such a line counts as standard output.
    """

    timestamp: datetime | None
    stderr: bool
    text: str


_LINE_FORM = re.compile(r"(?P<at>\d{4}-\d\d-\d\dT[0-9:.]+Z) (?P<stream>out|err) \| ")


def parse_line(line: str) -> LogLine:
    """Split a line of a log file (without its line break) as :func:`format_line` wrote it."""
    match = _LINE_FORM.match(line)
    if match is None:
        return LogLine(None, False, line)
    try:
        timestamp = datetime.fromisoformat(match["at"])
    except ValueError:
        return LogLine(None, False, line)
    return LogLine(timestamp, match["stream"] == "err", line[match.end() :])


async def _in_thread[**P, T](function: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Run blocking ``function`` in a worker thread and return its result.

    Cancelling the caller does not abandon the thread: the cancellation is raised only
    after the thread has finished, so whatever the caller holds (the writer's lock) stays
    held until then.
    """
    future = asyncio.ensure_future(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:
        while not future.done():
            try:
                await asyncio.wait({future})
            except asyncio.CancelledError:
                continue
        if not future.cancelled():
            future.exception()  # retrieved: the caller is cancelled and cannot see it
        raise


def _open_no_follow(path: Path, flags: int) -> int:
    """Open ``path`` with ``flags``, refusing a symbolic link as the last component."""
    return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


def _append(path: Path, data: bytes) -> int:
    """Append ``data`` to ``path``, creating it and its folders; return the new size."""
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = _open_no_follow(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    with open(descriptor, "ab") as stream:
        stream.write(data)
        return stream.tell()


def read_log(path: Path) -> str:
    """The text of a log file, or ``""`` when it does not exist. Blocking: use a thread."""
    try:
        descriptor = _open_no_follow(path, os.O_RDONLY)
    except FileNotFoundError:
        return ""
    with open(descriptor, "rb") as stream:
        return stream.read().decode("utf-8", errors="replace")


def load_log(path: Path) -> str | None:
    """Like :func:`read_log`, but ``None`` (logged) when the file cannot be read.

    Blocking: use a thread.
    """
    try:
        return read_log(path)
    except OSError:
        logger.warning("Cannot read the run log %s", path, exc_info=True)
        return None


def compact_log(path: Path, keep_bytes: int = KEEP_BYTES) -> int:
    """Keep the last ``keep_bytes`` of the log, from the first line starting in them.

    The kept lines follow :data:`TRUNCATION_MARKER`; the file is replaced atomically.
    Returns the size of the file. Blocking: run it in a thread.
    """
    descriptor = _open_no_follow(path, os.O_RDONLY)
    with open(descriptor, "rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size <= keep_bytes:
            return size
        # One byte more: if it is a line break, the kept part starts with a whole line.
        stream.seek(size - keep_bytes - 1)
        tail = stream.read()
    newline = tail.find(b"\n")
    kept = tail[newline + 1 :] if newline >= 0 else tail[1:]
    data = f"{TRUNCATION_MARKER}\n".encode() + kept
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.unlink(missing_ok=True)
    descriptor = _open_no_follow(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
    with open(descriptor, "wb") as stream:
        stream.write(data)
    temporary.replace(path)
    return len(data)


def _finish(path: Path, keep_bytes: int) -> int:
    """Create the log if the run wrote nothing, then cap it at ``keep_bytes``."""
    _append(path, b"")
    return compact_log(path, keep_bytes)


class RunLogWriter:
    """Writes the lines of one run to its log file without blocking the event loop.

    Lines are buffered and appended by a worker thread every ``flush_interval`` seconds,
    when the buffer reaches ``max_buffer_bytes`` (the caller then waits, which slows a
    flood of output down to the disk's pace) and at :meth:`close`. Write errors are logged
    once and never raised: a full disk must not fail the run.

    :attr:`written_seq` is the sequence number of the last line in the file, which lets a
    live reader skip lines it reads from the file and receives from the broker as well.
    """

    def __init__(
        self,
        path: Path,
        *,
        flush_interval: float = FLUSH_INTERVAL,
        max_buffer_bytes: int = MAX_BUFFER_BYTES,
        keep_bytes: int = KEEP_BYTES,
        compact_bytes: int = COMPACT_BYTES,
    ) -> None:
        self.path = path
        self._flush_interval = flush_interval
        self._max_buffer_bytes = max_buffer_bytes
        self._keep_bytes = keep_bytes
        self._compact_bytes = compact_bytes
        self._buffer: list[bytes] = []
        self._buffered_bytes = 0
        self._buffered_seq = 0
        self._written_seq = 0
        self._lock = asyncio.Lock()
        self._flusher: asyncio.Task[None] | None = None
        self._closing: asyncio.Task[None] | None = None
        self._failed = False

    @property
    def written_seq(self) -> int:
        """Sequence number of the last line handed to the file (0 before the first)."""
        return self._written_seq

    async def write(self, line: OutputLine) -> None:
        """Buffer ``line`` (already masked); lines after :meth:`close` are dropped."""
        if self._closing is not None:
            return
        data = f"{format_line(line)}\n".encode()
        self._buffer.append(data)
        self._buffered_bytes += len(data)
        self._buffered_seq = line.seq
        if self._flusher is None:
            self._flusher = asyncio.create_task(
                self._flush_periodically(), name=f"log-flush-{self.path}"
            )
        if self._buffered_bytes >= self._max_buffer_bytes:
            await self.flush()

    async def flush(self) -> None:
        """Write the buffered lines to the file now."""
        async with self._lock:
            await self._flush_locked()

    async def snapshot(self) -> tuple[str, int]:
        """Flush, then return the file's text and the sequence number of its last line.

        A file that cannot be read counts as empty.
        """
        async with self._lock:
            await self._flush_locked()
            text = await asyncio.to_thread(load_log, self.path)
            return text or "", self._written_seq

    async def close(self) -> None:
        """Write what is left, create the file if the run wrote nothing and cap its size.

        Cancelling a caller does not stop the closing: later calls wait until it is done.
        """
        if self._closing is None:
            self._closing = asyncio.create_task(self._close(), name=f"log-close-{self.path}")
        await asyncio.shield(self._closing)

    async def _close(self) -> None:
        if self._flusher is not None:
            # A flush in progress finishes its thread work before the flusher ends.
            self._flusher.cancel()
            # asyncio.wait never raises the flusher's cancellation into this task.
            await asyncio.wait({self._flusher})
        async with self._lock:
            await self._flush_locked()
            try:
                await _in_thread(_finish, self.path, self._keep_bytes)
            except OSError:
                self._report_failure()

    async def _flush_periodically(self) -> None:
        while True:
            await asyncio.sleep(self._flush_interval)
            await self.flush()

    async def _flush_locked(self) -> None:
        if not self._buffer:
            return
        data = b"".join(self._buffer)
        seq = self._buffered_seq
        self._buffer = []
        self._buffered_bytes = 0
        try:
            size = await _in_thread(_append, self.path, data)
            if size > self._compact_bytes:
                await _in_thread(compact_log, self.path, self._keep_bytes)
        except OSError:
            self._report_failure()
        finally:
            # Lines that could not be written are lost; readers must not wait for them.
            self._written_seq = seq

    def _report_failure(self) -> None:
        if not self._failed:
            self._failed = True
            logger.warning("Cannot write the run log %s", self.path, exc_info=True)
