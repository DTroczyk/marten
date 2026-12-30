"""Tests for event types, levels, templates and common properties (spec §5)."""

from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from marten.events import model
from marten.events.model import Event, EventLevel, EventType
from marten.masking import Masker

RUN: dict[str, Any] = {"script": "backup", "run_id": 7, "trigger": "cron", "target": "local"}
COMMON = {"Application": "Marten", "Script": "backup", "RunId": 7, "Trigger": "cron"}


@pytest.mark.parametrize(
    ("event", "event_type", "level", "template", "extra"),
    [
        (
            model.run_started(**RUN),
            EventType.RUN_STARTED,
            EventLevel.INFORMATION,
            "Run {RunId} of {Script} started by {Trigger}",
            {},
        ),
        (
            model.run_output(**RUN, line="hello", stream="stdout"),
            EventType.RUN_OUTPUT,
            EventLevel.INFORMATION,
            "{Line}",
            {"Line": "hello"},
        ),
        (
            model.run_output(**RUN, line="oops", stream="stderr"),
            EventType.RUN_OUTPUT,
            EventLevel.WARNING,
            "{Line}",
            {"Line": "oops"},
        ),
        (
            model.run_finished(**RUN, duration_ms=1200),
            EventType.RUN_FINISHED,
            EventLevel.INFORMATION,
            "Run {RunId} of {Script} finished in {DurationMs} ms",
            {"DurationMs": 1200},
        ),
        (
            model.run_failed(**RUN, exit_code=2, duration_ms=50),
            EventType.RUN_FAILED,
            EventLevel.ERROR,
            "Run {RunId} of {Script} failed with exit code {ExitCode} after {DurationMs} ms",
            {"ExitCode": 2, "DurationMs": 50},
        ),
        (
            model.run_timed_out(**RUN, duration_ms=60000),
            EventType.RUN_TIMED_OUT,
            EventLevel.ERROR,
            "Run {RunId} of {Script} timed out after {DurationMs} ms",
            {"DurationMs": 60000},
        ),
        (
            model.run_stopped(**RUN, duration_ms=1500),
            EventType.RUN_STOPPED,
            EventLevel.WARNING,
            "Run {RunId} of {Script} stopped after {DurationMs} ms",
            {"DurationMs": 1500},
        ),
        (
            model.run_skipped(**RUN),
            EventType.RUN_SKIPPED,
            EventLevel.WARNING,
            "Run of {Script} skipped: already running",
            {},
        ),
    ],
)
def test_run_events(
    event: Event,
    event_type: EventType,
    level: EventLevel,
    template: str,
    extra: dict[str, object],
) -> None:
    assert event.type == event_type
    assert event.level == level
    assert event.message_template == template
    assert dict(event.properties) == {**COMMON, "Target": "local", **extra}
    assert event.timestamp.tzinfo == UTC
    assert event.exception is None


def test_login_failed_has_client_ip_and_null_run_properties() -> None:
    event = model.login_failed("203.0.113.5")
    assert event.type == EventType.LOGIN_FAILED
    assert event.level == EventLevel.WARNING
    assert event.message_template == "Failed login from {ClientIp}"
    assert dict(event.properties) == {
        "Application": "Marten",
        "Script": None,
        "RunId": None,
        "Trigger": None,
        "Target": None,
        "ClientIp": "203.0.113.5",
    }


def test_app_error_carries_the_exception_and_escapes_braces() -> None:
    event = model.app_error("Reload of {scripts} failed", "Traceback ...\nValueError: x")
    assert event.type == EventType.APP_ERROR
    assert event.level == EventLevel.ERROR
    assert event.message_template == "Reload of {{scripts}} failed"
    assert event.exception == "Traceback ...\nValueError: x"
    assert event.properties["Script"] is None


def test_timestamps_are_converted_to_utc() -> None:
    local = datetime(2026, 7, 1, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    event = model.login_failed("::1", timestamp=local)
    assert event.timestamp == datetime(2026, 7, 1, 10, 0, tzinfo=UTC)
    assert event.timestamp.tzinfo == UTC


def test_events_are_immutable() -> None:
    event = model.login_failed("::1")
    with pytest.raises(AttributeError):
        event.level = EventLevel.ERROR  # type: ignore[misc]  # checking the runtime guard
    with pytest.raises(TypeError):
        event.properties["ClientIp"] = "x"  # type: ignore[index]  # read-only mapping


def test_masked_replaces_secrets_in_strings_only() -> None:
    event = model.run_output(**RUN, line="token=s3cret-value", stream="stdout")
    failure = model.app_error("failed with s3cret-value", "Error: s3cret-value")
    masker = Masker(["s3cret-value"])
    assert event.masked(masker).properties["Line"] == "token=***"
    assert event.masked(masker).properties["RunId"] == 7
    assert failure.masked(masker).message_template == "failed with ***"
    assert failure.masked(masker).exception == "Error: ***"
    assert event.masked(Masker()) is event
