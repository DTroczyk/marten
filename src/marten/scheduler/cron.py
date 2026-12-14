"""Fire times of the five-field cron expressions of ``script.yaml`` (spec §4).

Expressions are evaluated on the wall clock of the configured time zone (``TZ``), so a job
at ``30 2 * * *`` runs at 02:30 local time all year. When daylight saving time changes:

- a local time skipped when clocks go forward fires later by the length of the gap (in
  Europe/Warsaw, 02:30 on the night of the change to summer time fires at 03:30);
- a local time repeated when clocks go back fires once, at its first occurrence.

The functions are pure: times go in and come out as timezone-aware datetimes.
"""

from datetime import UTC, datetime, timedelta, tzinfo

from croniter import CroniterBadDateError, croniter

LOOKBACK = timedelta(hours=3)
"""Longer than any DST change: a time skipped within this window may still be due."""

MAX_CANDIDATES = 24 * 60
"""Wall-clock matches tried before giving up; around a DST change some are already past."""


def next_fire_time(expression: str, timezone: tzinfo, after: datetime) -> datetime | None:
    """The first time strictly after ``after`` at which ``expression`` fires, in UTC.

    ``expression`` is a five-field cron expression evaluated in ``timezone``; ``after`` must
    be timezone-aware. Returns ``None`` when the expression never matches a date (such as
    ``0 0 30 2 *``). Raises ``ValueError`` for a naive ``after`` or an invalid expression.
    """
    if after.tzinfo is None or after.utcoffset() is None:
        msg = f"naive datetime {after.isoformat()} given; use a timezone-aware datetime"
        raise ValueError(msg)
    candidates = croniter(expression, _wall_clock_start(timezone, after))
    for _ in range(MAX_CANDIDATES):
        try:
            candidate: datetime = candidates.get_next(datetime)
        except CroniterBadDateError:
            return None
        fire_time = _to_utc(candidate, timezone)
        # Wall-clock order and real order differ around DST changes: skip matches that
        # are not after ``after`` (already fired, or a repeated time's second occurrence).
        if fire_time > after:
            return fire_time
    return None


def _wall_clock_start(timezone: tzinfo, after: datetime) -> datetime:
    """The naive local time to search from, at minute resolution like cron.

    Shortly after clocks went forward the search starts earlier by the gap, so that a
    skipped time which fires shifted by the gap (and is still ahead) is found.
    """
    local = after.astimezone(timezone)
    earlier = (after - LOOKBACK).astimezone(timezone)
    offset_now = local.utcoffset() or timedelta(0)
    offset_before = earlier.utcoffset() or timedelta(0)
    shift = max(offset_now - offset_before, timedelta(0))
    start = local.replace(tzinfo=None, second=0, microsecond=0)
    return start - shift


def _to_utc(wall_clock: datetime, timezone: tzinfo) -> datetime:
    """The UTC instant of a naive local time.

    With ``fold=0`` a repeated time is its first occurrence and a skipped time is read with
    the offset in force before the change, which moves it forward by the gap (PEP 495).
    """
    return wall_clock.replace(tzinfo=timezone, fold=0).astimezone(UTC)
