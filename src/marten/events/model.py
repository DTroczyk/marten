"""Sink-independent events: names, levels, message templates and properties (spec §5).

These are a public contract: changing a name, level, template or property needs an ADR.
Build events only through the factory functions below.
"""

import dataclasses
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from marten.masking import Masker, escape_braces

APPLICATION = "Marten"
"""Value of the ``Application`` property on every event."""

type PropertyValue = str | int | float | bool | None


class EventType(StrEnum):
    """The kind of event, sent as the ``EventType`` property."""

    RUN_STARTED = "RunStarted"
    RUN_OUTPUT = "RunOutput"
    RUN_FINISHED = "RunFinished"
    RUN_FAILED = "RunFailed"
    RUN_TIMED_OUT = "RunTimedOut"
    RUN_SKIPPED = "RunSkipped"
    RUN_STOPPED = "RunStopped"
    APP_ERROR = "AppError"
    LOGIN_FAILED = "LoginFailed"


class EventLevel(StrEnum):
    """Severity of an event, named as in Serilog/Seq."""

    INFORMATION = "Information"
    WARNING = "Warning"
    ERROR = "Error"


@dataclasses.dataclass(frozen=True, slots=True)
class Event:
    """One immutable event; ``timestamp`` is timezone-aware UTC."""

    type: EventType
    level: EventLevel
    message_template: str
    properties: Mapping[str, PropertyValue]
    timestamp: datetime
    exception: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "properties", MappingProxyType(dict(self.properties)))

    def masked(self, masker: Masker) -> "Event":
        """A copy with every secret replaced in the template, string properties and exception."""
        if not masker:
            return self
        return dataclasses.replace(
            self,
            message_template=masker.mask(self.message_template),
            properties={
                name: masker.mask(value) if isinstance(value, str) else value
                for name, value in self.properties.items()
            },
            exception=masker.mask(self.exception) if self.exception is not None else None,
        )


def _now(timestamp: datetime | None) -> datetime:
    return datetime.now(UTC) if timestamp is None else timestamp.astimezone(UTC)


def _event(
    event_type: EventType,
    level: EventLevel,
    template: str,
    *,
    script: str | None = None,
    run_id: int | None = None,
    trigger: str | None = None,
    target: str | None = None,
    timestamp: datetime | None = None,
    exception: str | None = None,
    **extra: PropertyValue,
) -> Event:
    """An event with the common properties set; ``None`` marks "not applicable"."""
    properties: dict[str, PropertyValue] = {
        "Application": APPLICATION,
        "Script": script,
        "RunId": run_id,
        "Trigger": str(trigger) if trigger is not None else None,
        "Target": target,
        **extra,
    }
    return Event(event_type, level, template, properties, _now(timestamp), exception)


def run_started(
    *, script: str, run_id: int, trigger: str, target: str, timestamp: datetime | None = None
) -> Event:
    """``RunStarted``: a run's process is about to start."""
    return _event(
        EventType.RUN_STARTED,
        EventLevel.INFORMATION,
        "Run {RunId} of {Script} started by {Trigger}",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
    )


def run_output(
    *,
    script: str,
    run_id: int,
    trigger: str,
    target: str,
    line: str,
    stream: Literal["stdout", "stderr"],
    timestamp: datetime | None = None,
) -> Event:
    """``RunOutput``: one output line; stderr lines are warnings."""
    level = EventLevel.WARNING if stream == "stderr" else EventLevel.INFORMATION
    return _event(
        EventType.RUN_OUTPUT,
        level,
        "{Line}",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
        Line=line,
    )


def run_finished(
    *,
    script: str,
    run_id: int,
    trigger: str,
    target: str,
    duration_ms: int,
    timestamp: datetime | None = None,
) -> Event:
    """``RunFinished``: the run exited with code 0."""
    return _event(
        EventType.RUN_FINISHED,
        EventLevel.INFORMATION,
        "Run {RunId} of {Script} finished in {DurationMs} ms",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
        DurationMs=duration_ms,
    )


def run_failed(
    *,
    script: str,
    run_id: int,
    trigger: str,
    target: str,
    exit_code: int,
    duration_ms: int,
    timestamp: datetime | None = None,
) -> Event:
    """``RunFailed``: the run exited with a non-zero code."""
    return _event(
        EventType.RUN_FAILED,
        EventLevel.ERROR,
        "Run {RunId} of {Script} failed with exit code {ExitCode} after {DurationMs} ms",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
        ExitCode=exit_code,
        DurationMs=duration_ms,
    )


def run_timed_out(
    *,
    script: str,
    run_id: int,
    trigger: str,
    target: str,
    duration_ms: int,
    timestamp: datetime | None = None,
) -> Event:
    """``RunTimedOut``: the run was terminated after its timeout."""
    return _event(
        EventType.RUN_TIMED_OUT,
        EventLevel.ERROR,
        "Run {RunId} of {Script} timed out after {DurationMs} ms",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
        DurationMs=duration_ms,
    )


def run_stopped(
    *,
    script: str,
    run_id: int,
    trigger: str,
    target: str,
    duration_ms: int,
    timestamp: datetime | None = None,
) -> Event:
    """``RunStopped``: the run was stopped from the panel, or taken out of the queue
    (``DurationMs`` 0, ADR 0011)."""
    return _event(
        EventType.RUN_STOPPED,
        EventLevel.WARNING,
        "Run {RunId} of {Script} stopped after {DurationMs} ms",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
        DurationMs=duration_ms,
    )


def run_skipped(
    *,
    script: str,
    trigger: str,
    target: str,
    run_id: int | None = None,
    timestamp: datetime | None = None,
) -> Event:
    """``RunSkipped``: a run was not started because the script is already running."""
    return _event(
        EventType.RUN_SKIPPED,
        EventLevel.WARNING,
        "Run of {Script} skipped: already running",
        script=script,
        run_id=run_id,
        trigger=trigger,
        target=target,
        timestamp=timestamp,
    )


def app_error(message: str, exception: str, *, timestamp: datetime | None = None) -> Event:
    """``AppError``: an unexpected error in the app; ``exception`` holds the stack trace.

    The message becomes the template with its braces escaped, so it has no placeholders.
    """
    return _event(
        EventType.APP_ERROR,
        EventLevel.ERROR,
        escape_braces(message),
        timestamp=timestamp,
        exception=exception,
    )


def login_failed(client_ip: str, *, timestamp: datetime | None = None) -> Event:
    """``LoginFailed``: a wrong password was submitted from ``client_ip``."""
    return _event(
        EventType.LOGIN_FAILED,
        EventLevel.WARNING,
        "Failed login from {ClientIp}",
        timestamp=timestamp,
        ClientIp=client_ip,
    )
