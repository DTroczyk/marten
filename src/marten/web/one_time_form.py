"""The one-time run form and the one-time runs of a script on its detail page (spec §3, §8).

The date and time are read on the wall clock of ``TZ``; parameters use the run form's
fields and checks (:mod:`marten.web.run_form`). Skip reasons stored by the scheduler are
mapped to kinds the template words in the user's language.
"""

import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, tzinfo
from enum import StrEnum
from types import MappingProxyType
from typing import Final

from starlette.datastructures import FormData

from marten.db.models import ScheduledRun
from marten.masking import Masker
from marten.scheduler.service import INTERNAL_ERROR_REASON, LATE_REASON, MISSED_REASON
from marten.web.run_form import FormField, FormProblem
from marten.web.run_history import ShownParam, shown_params

DATE_FIELD = "run_date"
"""Form field of the date, ``YYYY-MM-DD`` as sent by ``<input type="date">``."""
TIME_FIELD = "run_time"
"""Form field of the time, ``HH:MM`` (or ``HH:MM:SS``) as sent by ``<input type="time">``."""

MAX_WHEN_TEXT = 32
"""Longest date or time text shown again in the form; longer text is invalid anyway."""

MIN_YEAR = 1970
"""Earliest year accepted; earlier dates are in the past anyway."""
MAX_YEARS_AHEAD = 100
"""How many years ahead a run may be scheduled, so every stored time can be shown in any zone."""

SKIPPED_RUNS_SHOWN = 5
"""Latest skipped one-time runs listed on the script detail page."""

_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME = re.compile(r"[0-9]{2}:[0-9]{2}(:[0-9]{2})?")


class WhenErrorCode(StrEnum):
    """What is wrong with the date or time of a one-time run."""

    REQUIRED = "required"
    INVALID_DATE = "invalid_date"
    INVALID_TIME = "invalid_time"
    OUT_OF_RANGE = "out_of_range"
    """The date is before :data:`MIN_YEAR` or more than :data:`MAX_YEARS_AHEAD` years ahead."""
    PAST = "past"


@dataclass(frozen=True)
class ScheduleForm:
    """The one-time run form as shown: submitted date and time, fields and problems."""

    fields: list[FormField]
    date: str = ""
    time: str = ""
    date_error: WhenErrorCode | None = None
    time_error: WhenErrorCode | None = None
    problems: list[FormProblem] = field(default_factory=list)

    @property
    def has_field_errors(self) -> bool:
        """Whether an error is shown next to a field."""
        return bool(self.date_error or self.time_error or any(f.error for f in self.fields))


@dataclass(frozen=True)
class RunAt:
    """The parsed date and time: the UTC instant, or the error of each field."""

    value: datetime | None
    date_error: WhenErrorCode | None = None
    time_error: WhenErrorCode | None = None


@dataclass(frozen=True)
class SkippedRun:
    """A skipped one-time run as listed: when it was due and why it was skipped.

    ``reason`` is ``missed``, ``late``, ``internal``, ``unknown`` (none recorded) or ``other``;
    ``detail`` holds the
    stored English text for ``other`` (why the run service refused the run).
    """

    run_at: datetime
    reason: str
    detail: str = ""


_KNOWN_REASONS: Final = MappingProxyType(
    {MISSED_REASON: "missed", LATE_REASON: "late", INTERNAL_ERROR_REASON: "internal"}
)


def skipped_run(row: ScheduledRun) -> SkippedRun:
    """Describe a skipped one-time run for the template."""
    text = row.reason or ""
    if not text:
        return SkippedRun(row.run_at, "unknown")
    kind = _KNOWN_REASONS.get(text)
    if kind is None:
        return SkippedRun(row.run_at, "other", text)
    return SkippedRun(row.run_at, kind)


@dataclass(frozen=True)
class PendingRun:
    """A pending one-time run as listed: its id, when it is due and its parameters by name,
    with secret values masked (``None``: hidden, as the secrets cannot be masked)."""

    id: int
    run_at: datetime
    params: list[ShownParam] | None


def pending_run(row: ScheduledRun, masker: Masker | None) -> PendingRun:
    """Describe a pending one-time run for the template, masking its parameter values.

    The values are hidden when there are some and ``masker`` is ``None``.
    """
    if not row.params:
        return PendingRun(row.id, row.run_at, [])
    if masker is None:
        return PendingRun(row.id, row.run_at, None)
    params = dict(sorted(row.params.items()))
    return PendingRun(row.id, row.run_at, shown_params(params, masker))


def submitted_text(form: FormData, name: str) -> str:
    """The text of a form field, ``""`` when absent or a file, cut to :data:`MAX_WHEN_TEXT`."""
    value = form.get(name)
    return value[:MAX_WHEN_TEXT] if isinstance(value, str) else ""


def _parse_date(text: str, today: date) -> date | WhenErrorCode:
    if not text:
        return WhenErrorCode.REQUIRED
    if not _DATE.fullmatch(text):
        return WhenErrorCode.INVALID_DATE
    try:
        day = date.fromisoformat(text)
    except ValueError:
        return WhenErrorCode.INVALID_DATE
    if not MIN_YEAR <= day.year <= today.year + MAX_YEARS_AHEAD:
        return WhenErrorCode.OUT_OF_RANGE
    return day


def _parse_time(text: str) -> time | WhenErrorCode:
    if not text:
        return WhenErrorCode.REQUIRED
    if not _TIME.fullmatch(text):
        return WhenErrorCode.INVALID_TIME
    try:
        return time.fromisoformat(text)
    except ValueError:
        return WhenErrorCode.INVALID_TIME


def parse_run_at(date_text: str, time_text: str, timezone: tzinfo, today: date) -> RunAt:
    """The UTC instant of a date and time on the wall clock of ``timezone``.

    Dates before :data:`MIN_YEAR` or more than :data:`MAX_YEARS_AHEAD` years after
    ``today`` are out of range, so every accepted time can be shown in any time zone.

    A time skipped by a daylight saving change is moved forward by the gap and a repeated
    time means its first occurrence, as for cron (PEP 495, ``fold=0``).
    """
    day = _parse_date(date_text, today)
    clock = _parse_time(time_text)
    if isinstance(day, WhenErrorCode) or isinstance(clock, WhenErrorCode):
        return RunAt(
            None,
            day if isinstance(day, WhenErrorCode) else None,
            clock if isinstance(clock, WhenErrorCode) else None,
        )
    local = datetime.combine(day, clock, tzinfo=timezone)
    try:
        return RunAt(local.astimezone(UTC))
    except OverflowError:  # only at the ends of the datetime range
        return RunAt(None, WhenErrorCode.INVALID_DATE)
