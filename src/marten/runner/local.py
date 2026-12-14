"""The local executor: runs a script as a child process of the app (spec §3).

The process starts from an argument list (never through a shell) in its own session, so
it leads a new process group. Ending a run (timeout, shutdown, or simply the script
exiting) always ends the whole group, so background processes that stay in the group
cannot outlive the run. A process that leaves the group (``setsid``, daemonizing) can.
"""

import asyncio
import contextlib
import logging
import os
import signal
from asyncio.subprocess import Process
from functools import partial
from typing import Any

from marten.manifest.model import resolve_local_command
from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest, ExecutionResult, LineCallback
from marten.runner.interpreters import interpreter_argv
from marten.runner.output import Stream

KILL_GRACE = 10.0
"""Seconds between SIGTERM and SIGKILL when a run times out (spec §3)."""

CANCEL_GRACE = 3.0
"""Seconds between SIGTERM and SIGKILL when the app shuts down during a run."""

DRAIN_TIMEOUT = 5.0
"""Seconds to finish reading output after the process group has ended.

Output pipes stay open only if a process escaped the group (``setsid``); reading stops then.
"""

MAX_LINE_BYTES = 1024 * 1024
"""Longer lines are split into pieces of at most this many bytes.

This only bounds memory: the run service masks secrets in whole lines and splits them for
display afterwards, so a secret is never cut in half before masking unless it crosses this
limit.
"""

READ_SIZE = 64 * 1024

type _Readers = asyncio.Future[tuple[None, None]]

logger = logging.getLogger(__name__)


def _decode(raw: bytes | bytearray) -> str:
    """Text of one line: invalid UTF-8 is replaced, a trailing carriage return dropped."""
    return raw.decode("utf-8", errors="replace").removesuffix("\r")


def _split_point(buffer: bytearray, start: int, limit: int) -> int:
    """Where to cut an oversized line, moved back so no UTF-8 character is split."""
    cut = start + limit
    while cut > start and buffer[cut] & 0xC0 == 0x80:
        cut -= 1
    return cut if cut > start else start + limit


async def read_lines(
    reader: asyncio.StreamReader,
    stream: Stream,
    on_line: LineCallback,
    *,
    max_line_bytes: int = MAX_LINE_BYTES,
) -> None:
    """Pass every line of ``reader`` to ``on_line`` until end of file.

    Unlike ``StreamReader.readline`` this never fails on long lines: a line longer than
    ``max_line_bytes`` is delivered in several pieces. A last line without a line break is
    delivered too.
    """
    buffer = bytearray()
    while chunk := await reader.read(READ_SIZE):
        buffer += chunk
        start = 0
        while True:
            newline = buffer.find(b"\n", start)
            if newline != -1 and newline - start <= max_line_bytes:
                await on_line(stream, _decode(buffer[start:newline]))
                start = newline + 1
            elif len(buffer) - start > max_line_bytes:
                cut = _split_point(buffer, start, max_line_bytes)
                await on_line(stream, _decode(buffer[start:cut]))
                start = cut
            else:
                break
        del buffer[:start]
    if buffer:
        await on_line(stream, _decode(buffer))


def _signal_group(pgid: int, signum: signal.Signals) -> None:
    """Send ``signum`` to every process in the group; an empty group is fine."""
    with contextlib.suppress(ProcessLookupError):
        os.killpg(pgid, signum)


class _OutputPipes:
    """The stdout and stderr pipes of one process, owned by the executor.

    asyncio's own pipes would make ``Process.wait`` wait until every process holding them
    has closed them, so it would hang on a background process that left the group. With
    separate pipes, waiting for the exit and reading the output are independent.
    """

    def __init__(self) -> None:
        self._read_ends: list[int] = []
        self._write_ends: list[int] = []
        for _ in range(2):
            read_end, write_end = os.pipe()
            self._read_ends.append(read_end)
            self._write_ends.append(write_end)
        self._transports: list[asyncio.BaseTransport] = []

    @property
    def stdout(self) -> int:
        """Write end the child gets as stdout."""
        return self._write_ends[0]

    @property
    def stderr(self) -> int:
        """Write end the child gets as stderr."""
        return self._write_ends[1]

    def close_write_ends(self) -> None:
        """Close the parent's copies of the write ends, so reading ends with the writers."""
        for fd in self._write_ends:
            os.close(fd)
        self._write_ends = []

    async def connect(self) -> tuple[asyncio.StreamReader, asyncio.StreamReader]:
        """Stream readers for stdout and stderr; the pipes are closed by :meth:`close`."""
        loop = asyncio.get_running_loop()
        readers: list[asyncio.StreamReader] = []
        while self._read_ends:
            pipe = os.fdopen(self._read_ends.pop(0), "rb", buffering=0)
            reader = asyncio.StreamReader()
            protocol = partial(asyncio.StreamReaderProtocol, reader)
            transport, _ = await loop.connect_read_pipe(protocol, pipe)
            self._transports.append(transport)
            readers.append(reader)
        return readers[0], readers[1]

    def close(self) -> None:
        """Close every pipe end still open."""
        for fd in self._read_ends + self._write_ends:
            os.close(fd)
        self._read_ends = []
        self._write_ends = []
        for transport in self._transports:
            transport.close()


class LocalExecutor:
    """Runs local ``.py`` and ``.sh`` scripts in the script folder.

    ``kill_grace`` is the wait between SIGTERM and SIGKILL on timeout, ``cancel_grace`` the
    same on shutdown; tests shorten them.
    """

    def __init__(
        self,
        *,
        kill_grace: float = KILL_GRACE,
        cancel_grace: float = CANCEL_GRACE,
        drain_timeout: float = DRAIN_TIMEOUT,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        self._kill_grace = kill_grace
        self._cancel_grace = cancel_grace
        self._drain_timeout = drain_timeout
        self._max_line_bytes = max_line_bytes

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        """Run the script, stream its output and return how it ended.

        Raises :class:`RunStartError` if the command no longer resolves inside the script
        folder or the interpreter cannot be started.
        """
        try:
            command = resolve_local_command(request.script_dir, request.command)
        except ValueError as exc:
            msg = f"run.command {exc}"
            raise RunStartError(msg) from None
        argv = interpreter_argv(command)
        pipes = _OutputPipes()
        try:
            process = await self._spawn(argv, request, pipes)
            return await self._follow(process, pipes, request.timeout, on_line)
        finally:
            pipes.close()

    async def _spawn(
        self, argv: list[str], request: ExecutionRequest, pipes: _OutputPipes
    ) -> Process:
        """Start the process in a new session (and so a new process group)."""
        try:
            return await asyncio.create_subprocess_exec(
                *argv,
                cwd=request.script_dir,
                env=dict(request.environment),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=pipes.stdout,
                stderr=pipes.stderr,
                start_new_session=True,
            )
        except OSError as exc:
            msg = f"cannot start {argv[0]}: {exc.strerror}"
            raise RunStartError(msg) from None
        finally:
            pipes.close_write_ends()

    async def _follow(
        self, process: Process, pipes: _OutputPipes, seconds: float, on_line: LineCallback
    ) -> ExecutionResult:
        """Stream the output, enforce the timeout and return how the process ended."""
        try:
            stdout, stderr = await pipes.connect()
            limit = self._max_line_bytes
            readers = asyncio.gather(
                read_lines(stdout, "stdout", on_line, max_line_bytes=limit),
                read_lines(stderr, "stderr", on_line, max_line_bytes=limit),
            )
            try:
                timed_out = await self._wait(process, readers, seconds)
                await self._drain(readers)
            except BaseException:
                readers.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers
                raise
        except BaseException:
            # Cancelled (shutdown) or an output callback failed: never leave the group behind.
            await self._terminate(process, self._cancel_grace)
            raise
        return ExecutionResult(exit_code=await process.wait(), timed_out=timed_out)

    async def _wait(self, process: Process, readers: _Readers, seconds: float) -> bool:
        """Wait for the process to exit; return whether it had to be terminated.

        A failing output reader raises its error at once instead of after the exit: the
        script would otherwise block on a full pipe until the timeout.
        """
        exited = asyncio.create_task(process.wait())
        watched: set[asyncio.Future[Any]] = {exited, readers}
        try:
            async with asyncio.timeout(seconds):
                while not exited.done():
                    done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                    if readers in done:
                        readers.result()  # raises the error of a failed reader
                        watched.discard(readers)
        except TimeoutError:
            await self._terminate(process, self._kill_grace)
            return True
        finally:
            exited.cancel()
        # Background processes the script left behind end with its run.
        _signal_group(process.pid, signal.SIGKILL)
        return False

    async def _terminate(self, process: Process, grace: float) -> None:
        """SIGTERM the process group, then SIGKILL whatever is left after ``grace`` seconds."""
        _signal_group(process.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(process.wait(), grace)
        _signal_group(process.pid, signal.SIGKILL)
        await process.wait()

    async def _drain(self, readers: _Readers) -> None:
        """Finish reading output; give up if the pipes stay open after the group ended."""
        try:
            await asyncio.wait_for(readers, self._drain_timeout)
        except TimeoutError:
            logger.warning(
                "Output still open %.0f s after the run ended (a process left the run's "
                "process group); the rest of its output is not read",
                self._drain_timeout,
            )
