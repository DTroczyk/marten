"""The interface every executor implements: local now, SSH hosts later (M1-07)."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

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


@dataclass(frozen=True)
class ExecutionResult:
    """How a process ended.

    ``exit_code`` is the process's exit status; negative values mean it was killed by that
    signal (Python's convention).
    """

    exit_code: int
    timed_out: bool = False


class Executor(Protocol):
    """Runs one request to completion, streaming its output to ``on_line``.

    On timeout the process is terminated and the result says ``timed_out``. If the calling
    task is cancelled (app shutdown), the process is terminated before the cancellation
    propagates. Raises :class:`~marten.runner.errors.RunStartError` when the process
    cannot be started.
    """

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        """Execute ``request`` and return how it ended."""
        ...
