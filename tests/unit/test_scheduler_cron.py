"""Tests for cron fire times, including DST changes in Europe/Warsaw."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from marten.scheduler import cron
from marten.scheduler.cron import next_fire_time

WARSAW = ZoneInfo("Europe/Warsaw")


def utc(year: int, month: int, day: int, hour: int = 0, minute: int = 0) -> datetime:
    return datetime(year, month, day, hour, minute, tzinfo=UTC)


def fire_times(expression: str, after: datetime, count: int) -> list[datetime]:
    times: list[datetime] = []
    for _ in range(count):
        fire_time = next_fire_time(expression, WARSAW, after)
        assert fire_time is not None
        times.append(fire_time)
        after = fire_time
    return times


def test_evaluated_on_the_local_wall_clock() -> None:
    # 02:30 local is 01:30 UTC in winter and 00:30 UTC in summer.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 1, 10, 12)) == utc(2026, 1, 11, 1, 30)
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 7, 10, 12)) == utc(2026, 7, 11, 0, 30)


def test_result_is_utc_and_strictly_after() -> None:
    after = utc(2026, 1, 10, 1, 30)
    result = next_fire_time("30 2 * * *", WARSAW, after)
    assert result == utc(2026, 1, 11, 1, 30)
    assert result is not None
    assert result.tzinfo is UTC


def test_seconds_of_after_are_ignored() -> None:
    after = datetime(2026, 1, 10, 10, 0, 30, tzinfo=UTC)
    assert next_fire_time("* * * * *", UTC, after) == utc(2026, 1, 10, 10, 1)
    assert next_fire_time("* * * * *", UTC, datetime(2026, 1, 10, 9, 59, 59, tzinfo=UTC)) == utc(
        2026, 1, 10, 10
    )


def test_after_in_another_timezone() -> None:
    after = datetime(2026, 1, 10, 12, tzinfo=ZoneInfo("America/New_York"))
    assert next_fire_time("0 9 * * *", WARSAW, after) == utc(2026, 1, 11, 8)


def test_skipped_time_fires_later_by_the_gap() -> None:
    # 2026-03-29: clocks go from 02:00 CET to 03:00 CEST (01:00 UTC); 02:30 does not exist.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 3, 28, 12)) == utc(2026, 3, 29, 1, 30)
    # Asked after the change but before 03:30 CEST, the shifted run is still ahead.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 3, 29, 1, 10)) == utc(2026, 3, 29, 1, 30)
    # After it, the next one is the next day, in summer time.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 3, 29, 1, 30)) == utc(2026, 3, 30, 0, 30)


def test_frequent_job_across_the_spring_change_fires_once_per_real_time() -> None:
    times = fire_times("*/15 * * * *", utc(2026, 3, 29, 0, 30), 6)
    assert times == [
        utc(2026, 3, 29, 0, 45),  # 01:45 CET
        utc(2026, 3, 29, 1, 0),  # 02:00 does not exist: 03:00 CEST
        utc(2026, 3, 29, 1, 15),
        utc(2026, 3, 29, 1, 30),
        utc(2026, 3, 29, 1, 45),
        utc(2026, 3, 29, 2, 0),
    ]


def test_repeated_time_fires_once_at_its_first_occurrence() -> None:
    # 2026-10-25: clocks go from 03:00 CEST back to 02:00 CET (01:00 UTC); 02:30 happens twice.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 10, 24, 12)) == utc(2026, 10, 25, 0, 30)
    # During the second 02:30 (CET) it does not fire again.
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 10, 25, 0, 30)) == utc(
        2026, 10, 26, 1, 30
    )
    assert next_fire_time("30 2 * * *", WARSAW, utc(2026, 10, 25, 1, 10)) == utc(
        2026, 10, 26, 1, 30
    )


def test_every_hour_job_keeps_real_time_through_the_repeated_hour() -> None:
    # Vixie cron: with `*` as the hour, the repeated 02:00-02:59 hour fires again.
    times = fire_times("*/15 * * * *", utc(2026, 10, 24, 23, 50), 10)
    assert times == [utc(2026, 10, 25, 0, minute) for minute in (0, 15, 30, 45)] + [
        utc(2026, 10, 25, 1, minute)
        for minute in (0, 15, 30, 45)  # 02:00-02:45 CET
    ] + [utc(2026, 10, 25, 2, 0), utc(2026, 10, 25, 2, 15)]  # 03:00 CET onwards
    hourly = fire_times("0 * * * *", utc(2026, 10, 24, 23, 30), 3)
    assert hourly == [utc(2026, 10, 25, 0), utc(2026, 10, 25, 1), utc(2026, 10, 25, 2)]
    # Asked during either occurrence of the repeated hour, the next real time comes next.
    assert next_fire_time("*/5 * * * *", WARSAW, utc(2026, 10, 25, 0, 57)) == utc(2026, 10, 25, 1)
    assert next_fire_time("*/5 * * * *", WARSAW, utc(2026, 10, 25, 1, 7)) == utc(
        2026, 10, 25, 1, 10
    )


def test_job_with_a_specific_hour_fires_once_in_the_repeated_hour() -> None:
    times = fire_times("*/30 2 * * *", utc(2026, 10, 24, 12), 3)
    assert times == [utc(2026, 10, 25, 0, 0), utc(2026, 10, 25, 0, 30), utc(2026, 10, 26, 1, 0)]


def test_skipped_times_that_coincide_with_later_times_fire_once() -> None:
    # 02:00 and 02:30 do not exist on 2026-03-29; shifted, they meet 03:00 and 03:30 CEST.
    times = fire_times("0,30 2,3 * * *", utc(2026, 3, 28, 12), 3)
    assert times == [utc(2026, 3, 29, 1, 0), utc(2026, 3, 29, 1, 30), utc(2026, 3, 30, 0, 0)]


def test_search_limit_raises_instead_of_guessing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cron, "MAX_CANDIDATES", 1)
    # Near the autumn change the search starts three hours early: one candidate is not enough.
    with pytest.raises(RuntimeError, match="no fire time of"):
        next_fire_time("*/15 * * * *", WARSAW, utc(2026, 10, 25, 0, 50))


def test_expression_that_never_matches() -> None:
    assert next_fire_time("0 0 30 2 *", WARSAW, utc(2026, 1, 1)) is None


def test_invalid_input_is_rejected() -> None:
    with pytest.raises(ValueError, match="naive"):
        next_fire_time("* * * * *", WARSAW, datetime(2026, 1, 1))  # naive on purpose
    with pytest.raises(ValueError):  # croniter's own message
        next_fire_time("not a cron", WARSAW, utc(2026, 1, 1))
