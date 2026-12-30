"""The local executor: runs a script as a child process of the app (spec §3).

The process starts from an argument list (never through a shell) in its own session, so
it leads a new process group. Ending a run (timeout, stop request, shutdown, or simply the
script exiting) always ends the whole group, so background processes that stay in the group
cannot outlive the run. A process that leaves the group (``setsid``, daemonizing) can.
"""

import asyncio
import contextlib
import logging
import os
import signal
from asyncio.subprocess import Process
from functools import partial

from marten.manifest.model import resolve_local_command
from marten.runner.errors import RunStartError
from marten.runner.executor import (
    Ending,
    ExecutionRequest,
    ExecutionResult,
    LineCallback,
    wait_for_exit,
)
from marten.runner.interpreters import interpreter_argv
from marten.runner.lines import MAX_LINE_BYTES, read_lines

KILL_GRACE = 10.0
"""Seconds between SIGTERM and SIGKILL when a run times out or is stopped (spec §3)."""

CANCEL_GRACE = 3.0
"""Seconds between SIGTERM and SIGKILL when the app shuts down during a run."""

DRAIN_TIMEOUT = 5.0
"""Seconds to finish reading output after the process group has ended.

Output pipes stay open only if a process escaped the group (``setsid``); reading stops then.
"""

type _Readers = asyncio.Future[tuple[None, None]]

logger = logging.getLogger(__name__)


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

    ``kill_grace`` is the wait between SIGTERM and SIGKILL on timeout or a stop request,
    ``cancel_grace`` the same on shutdown; tests shorten them.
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
            return await self._follow(process, pipes, request, on_line)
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
        self,
        process: Process,
        pipes: _OutputPipes,
        request: ExecutionRequest,
        on_line: LineCallback,
    ) -> ExecutionResult:
        """Stream the output, enforce the timeout, act on a stop request and return how the
        process ended."""
        try:
            stdout, stderr = await pipes.connect()
            limit = self._max_line_bytes
            readers = asyncio.gather(
                read_lines(stdout, "stdout", on_line, max_line_bytes=limit),
                read_lines(stderr, "stderr", on_line, max_line_bytes=limit),
            )
            try:
                ending = await self._wait(process, readers, request)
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
        return ExecutionResult(
            exit_code=await process.wait(),
            timed_out=ending is Ending.TIMED_OUT,
            stopped=ending is Ending.STOPPED,
        )

    async def _wait(self, process: Process, readers: _Readers, request: ExecutionRequest) -> Ending:
        """Wait for the process to exit, terminating it on timeout or a stop request.

        A failing output reader raises its error at once (see :func:`wait_for_exit`).
        """
        exited = asyncio.create_task(process.wait())
        try:
            ending = await wait_for_exit(exited, readers, request.timeout, request.stop)
        finally:
            exited.cancel()
        if ending is Ending.STOPPED and process.returncode is not None:
            # The script ended on its own before the stop reached it: keep its result.
            ending = Ending.EXITED
        if ending is Ending.EXITED:
            # Background processes the script left behind end with its run.
            _signal_group(process.pid, signal.SIGKILL)
        else:
            await self._terminate(process, self._kill_grace)
        return ending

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
