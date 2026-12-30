"""The interface every executor implements: local now, SSH hosts later (M1-07)."""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import Enum, auto
from pathlib import Path
from typing import Any, Protocol

from marten.runner.output import Stream

type LineCallback = Callable[[Stream, str], Awaitable[None]]
"""Receives every output line (without its line break) in the order of its stream."""


@dataclass(frozen=True)
class ExecutionRequest:
    """What to execute and how; built by the run service from a manifest."""

    script_dir: Path
    command: str
    """``run.command`` from the manifest; each executor interprets it for its target."""
    environment: Mapping[str, str]
    timeout: float
    """Seconds before the run is terminated."""
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    """Set to stop the run (ADR 0011); the executor ends it as on timeout."""


@dataclass(frozen=True)
class ExecutionResult:
    """How a process ended.

    ``exit_code`` is the process's exit status; negative values mean it was killed by that
    signal (Python's convention). ``timed_out`` and ``stopped`` say that the executor ended
    the process because of the timeout or a stop request; a process that exited on its own
    has neither, even if a stop was requested meanwhile.
    """

    exit_code: int
    timed_out: bool = False
    stopped: bool = False


class Executor(Protocol):
    """Runs one request to completion, streaming its output to ``on_line``.

    On timeout the process is terminated and the result says ``timed_out``. When
    ``request.stop`` is set, the process is terminated the same way and the result says
    ``stopped``. If the calling task is cancelled (app shutdown), the process is terminated
    before the cancellation propagates. Raises :class:`~marten.runner.errors.RunStartError`
    when the process cannot be started.
    """

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        """Execute ``request`` and return how it ended."""
        ...


class Ending(Enum):
    """Why an executor stopped waiting for a process (:func:`wait_for_exit`)."""

    EXITED = auto()
    """The process exited on its own."""
    TIMED_OUT = auto()
    """The timeout passed; the executor terminates the process."""
    STOPPED = auto()
    """A stop was requested; the executor terminates the process."""


async def wait_for_exit(
    exited: asyncio.Future[Any],
    readers: asyncio.Future[Any],
    seconds: float,
    stop: asyncio.Event,
) -> Ending:
    """Wait until ``exited`` is done, ``seconds`` have passed or ``stop`` is set.

    A process that has exited wins over a stop request seen at the same time, so its real
    result is kept. A failing output reader (``readers``) raises its error at once instead
    of after the exit: the process would otherwise block on a full pipe until the timeout.
    """
    stopped = asyncio.create_task(stop.wait())
    watched: set[asyncio.Future[Any]] = {exited, readers, stopped}
    try:
        async with asyncio.timeout(seconds):
            while not exited.done():
                done, _ = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
                if readers in done:
                    readers.result()  # raises the error of a failed reader
                    watched.discard(readers)
                if stopped in done and not exited.done():
                    return Ending.STOPPED
    except TimeoutError:
        return Ending.TIMED_OUT
    finally:
        stopped.cancel()
    return Ending.EXITED
