"""Tests for reading the date and time of a one-time run and describing skipped runs."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest

from marten.db.models import ScheduledRun, ScheduledRunStatus
from marten.scheduler.service import INTERNAL_ERROR_REASON, LATE_REASON, MISSED_REASON
from marten.web.one_time_form import RunAt, SkippedRun, WhenErrorCode, parse_run_at, skipped_run

WARSAW = ZoneInfo("Europe/Warsaw")
TODAY = date(2026, 1, 1)


def test_local_date_and_time_become_utc() -> None:
    assert parse_run_at("2026-07-01", "14:30", WARSAW, TODAY) == RunAt(
        datetime(2026, 7, 1, 12, 30, tzinfo=UTC)
    )
    assert parse_run_at("2026-01-10", "14:30:15", WARSAW, TODAY) == RunAt(
        datetime(2026, 1, 10, 13, 30, 15, tzinfo=UTC)
    )


def test_skipped_spring_time_moves_forward_by_the_gap() -> None:
    # 02:30 does not exist on 2026-03-29 in Warsaw: it means 03:30 CEST.
    assert parse_run_at("2026-03-29", "02:30", WARSAW, TODAY).value == datetime(
        2026, 3, 29, 1, 30, tzinfo=UTC
    )


def test_repeated_autumn_time_is_its_first_occurrence() -> None:
    # 02:30 happens twice on 2026-10-25 in Warsaw; the first is 02:30 CEST.
    assert parse_run_at("2026-10-25", "02:30", WARSAW, TODAY).value == datetime(
        2026, 10, 25, 0, 30, tzinfo=UTC
    )


@pytest.mark.parametrize(
    ("date", "time", "expected"),
    [
        ("", "", RunAt(None, WhenErrorCode.REQUIRED, WhenErrorCode.REQUIRED)),
        ("2026-13-01", "10:00", RunAt(None, WhenErrorCode.INVALID_DATE)),
        ("2026-W01-1", "10:00", RunAt(None, WhenErrorCode.INVALID_DATE)),
        ("2026-01-01", "24:00", RunAt(None, None, WhenErrorCode.INVALID_TIME)),
        ("2026-01-01", "1000", RunAt(None, None, WhenErrorCode.INVALID_TIME)),
        ("2026-01-01", "", RunAt(None, None, WhenErrorCode.REQUIRED)),
    ],
)
def test_invalid_input_names_the_field(date: str, time: str, expected: RunAt) -> None:
    assert parse_run_at(date, time, WARSAW, TODAY) == expected


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (MISSED_REASON, ("missed", "")),
        (LATE_REASON, ("late", "")),
        (INTERNAL_ERROR_REASON, ("internal", "")),
        ("secret TOKEN is missing", ("other", "secret TOKEN is missing")),
        (None, ("unknown", "")),
        ("", ("unknown", "")),
    ],
)
def test_skip_reasons_are_mapped_to_kinds(reason: str | None, expected: tuple[str, str]) -> None:
    run_at = datetime(2026, 1, 1, tzinfo=UTC)
    row = ScheduledRun(
        script_id="job", run_at=run_at, status=ScheduledRunStatus.SKIPPED, reason=reason
    )
    assert skipped_run(row) == SkippedRun(run_at, *expected)


@pytest.mark.parametrize(
    ("day", "time", "expected"),
    [
        ("0001-01-01", "00:00", RunAt(None, WhenErrorCode.OUT_OF_RANGE)),
        ("1969-12-31", "23:59", RunAt(None, WhenErrorCode.OUT_OF_RANGE)),
        ("2127-01-01", "00:00", RunAt(None, WhenErrorCode.OUT_OF_RANGE)),
        ("9999-12-31", "23:00", RunAt(None, WhenErrorCode.OUT_OF_RANGE)),
        ("2126-12-31", "23:00", RunAt(datetime(2126, 12, 31, 22, 0, tzinfo=UTC))),
        ("1970-01-01", "02:00", RunAt(datetime(1970, 1, 1, 1, 0, tzinfo=UTC))),
    ],
)
def test_dates_are_limited_to_a_range_every_zone_can_show(
    day: str, time: str, expected: RunAt
) -> None:
    assert parse_run_at(day, time, WARSAW, TODAY) == expected


def test_time_beyond_the_datetime_range_is_an_invalid_date() -> None:
    # Only reachable near year 9999: 23:00 in New York is already year 10000 in UTC.
    result = parse_run_at("9999-12-31", "23:00", ZoneInfo("America/New_York"), date(9950, 1, 1))
    assert result == RunAt(None, WhenErrorCode.INVALID_DATE)
