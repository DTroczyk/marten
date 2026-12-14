"""Fire times of the five-field cron expressions of ``script.yaml`` (spec §4).

Expressions are evaluated on the wall clock of the configured time zone (``TZ``), so a job
at ``30 2 * * *`` runs at 02:30 local time all year. When daylight saving time changes:

- a local time skipped when clocks go forward fires later by the length of the gap (in
  Europe/Warsaw, 02:30 on the night of the change to summer time fires at 03:30);
- a local time repeated when clocks go back fires once, at its first occurrence, unless the
  hour field is ``*``: such jobs follow real time and fire in the repeated hour again (as in
  Vixie cron, ``*/15 * * * *`` keeps firing every 15 minutes).

The functions are pure: times go in and come out as timezone-aware datetimes.
"""

from datetime import UTC, datetime, timedelta, tzinfo

from croniter import CroniterBadDateError, croniter

LOOKBACK = timedelta(hours=3)
"""Longer than any DST change; how far around a change the search looks."""

MAX_CANDIDATES = 24 * 60
"""Wall-clock matches tried at most; the search around a DST change needs a few hundred."""

_CRON_FIELDS = 5
_HOUR_FIELD = 1


def next_fire_time(expression: str, timezone: tzinfo, after: datetime) -> datetime | None:
    """The first time strictly after ``after`` at which ``expression`` fires, in UTC.

    ``expression`` is a five-field cron expression evaluated in ``timezone``; ``after`` must
    be timezone-aware. Calling it again with the result as ``after`` gives every fire time
    once, in order. Returns ``None`` when the expression never matches a date (such as
    ``0 0 30 2 *``). Raises ``ValueError`` for a naive ``after`` or an invalid expression.
    """
    if after.tzinfo is None or after.utcoffset() is None:
        msg = f"naive datetime {after.isoformat()} given; use a timezone-aware datetime"
        raise ValueError(msg)
    fields = expression.split()
    every_hour = len(fields) == _CRON_FIELDS and fields[_HOUR_FIELD] == "*"
    # Near a DST change the wall-clock order of matches differs from their real order, so
    # the search starts earlier and keeps the earliest match after ``after``.
    start = after - LOOKBACK if _near_dst_change(timezone, after) else after
    candidates = croniter(expression, _wall_clock(start, timezone))
    best: datetime | None = None
    best_wall_clock: datetime | None = None
    for _ in range(MAX_CANDIDATES):
        try:
            candidate: datetime = candidates.get_next(datetime)
        except CroniterBadDateError:
            return best
        if best_wall_clock is not None and candidate - best_wall_clock > LOOKBACK:
            return best
        for fire_time in _instants(candidate, timezone, every_hour=every_hour):
            if fire_time > after and (best is None or fire_time < best):
                best, best_wall_clock = fire_time, candidate
        if best is not None and not _near_dst_change(timezone, best):
            return best
    msg = f"no fire time of {expression!r} found within {MAX_CANDIDATES} candidates"
    raise RuntimeError(msg)


def _near_dst_change(timezone: tzinfo, moment: datetime) -> bool:
    """Whether the UTC offset of ``timezone`` changes within ``LOOKBACK`` of ``moment``."""
    offsets = {(moment + delta).astimezone(timezone).utcoffset() for delta in (-LOOKBACK, LOOKBACK)}
    offsets.add(moment.astimezone(timezone).utcoffset())
    return len(offsets) > 1


def _wall_clock(moment: datetime, timezone: tzinfo) -> datetime:
    """The naive local time of ``moment``, at minute resolution like cron."""
    return moment.astimezone(timezone).replace(tzinfo=None, second=0, microsecond=0)


def _instants(wall_clock: datetime, timezone: tzinfo, *, every_hour: bool) -> list[datetime]:
    """The UTC instants at which a naive local time fires.

    With ``fold=0`` a repeated time is its first occurrence and a skipped time is read with
    the offset in force before the change, which moves it forward by the gap (PEP 495).
    Jobs that run every hour also fire at the second occurrence of a repeated time.
    """
    first = wall_clock.replace(tzinfo=timezone, fold=0).astimezone(UTC)
    if not every_hour:
        return [first]
    second = wall_clock.replace(tzinfo=timezone, fold=1).astimezone(UTC)
    repeated = second != first and _wall_clock(second, timezone) == wall_clock
    return [first, second] if repeated else [first]
