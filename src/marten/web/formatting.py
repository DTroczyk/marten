"""Dates, times, durations and numbers formatted for the active language (spec §10).

The functions take a Babel locale and the configured time zone explicitly; templates get them
as filters bound to the request's localization: ``{{ run.started_at | timestamp }}``,
``| datetime``, ``| date``, ``| time``, ``| duration`` (from milliseconds) and ``| number``.

Pages show points in time with :func:`format_timestamp` (through the ``timestamp`` macro of
``_labels.html``), so every page uses the same form; log lines use :func:`format_clock`.
"""

from datetime import datetime, tzinfo
from decimal import Decimal
from typing import Literal

import jinja2
from babel import Locale, dates, lists, numbers, units

from marten.web.i18n import context_localization

type Width = Literal["short", "medium", "long", "full"]
type DurationLength = Literal["short", "long"]

_DURATION_UNITS = (
    ("duration-day", 86_400_000),
    ("duration-hour", 3_600_000),
    ("duration-minute", 60_000),
    ("duration-second", 1_000),
)
_SIZE_UNITS = (
    ("digital-kilobyte", 1_000),
    ("digital-megabyte", 1_000_000),
    ("digital-gigabyte", 1_000_000_000),
)
_LIST_STYLES: dict[DurationLength, Literal["unit", "unit-narrow"]] = {
    "short": "unit-narrow",
    "long": "unit",
}


def _local(value: datetime, timezone: tzinfo) -> datetime:
    """``value`` converted to ``timezone``; naive datetimes are rejected (timestamps are UTC)."""
    if value.tzinfo is None or value.utcoffset() is None:
        msg = f"naive datetime {value.isoformat()} given; use a timezone-aware datetime"
        raise ValueError(msg)
    return value.astimezone(timezone)


def format_datetime(
    value: datetime, locale: Locale, timezone: tzinfo, width: Width = "medium"
) -> str:
    """Date and time of an aware ``value`` in ``timezone``, e.g. ``5 sty 2026, 14:04:05``."""
    return dates.format_datetime(_local(value, timezone), width, locale=locale)


def format_date(value: datetime, locale: Locale, timezone: tzinfo, width: Width = "medium") -> str:
    """The calendar date of an aware ``value`` in ``timezone``, e.g. ``Jan 5, 2026``."""
    return dates.format_date(_local(value, timezone).date(), width, locale=locale)


def format_time(value: datetime, locale: Locale, timezone: tzinfo, width: Width = "short") -> str:
    """The time of day of an aware ``value`` in ``timezone``, e.g. ``2:04 PM`` or ``14:04``."""
    return dates.format_time(_local(value, timezone), width, locale=locale)


def format_timestamp(value: datetime, locale: Locale, timezone: tzinfo) -> str:
    """The form of a point in time used across the UI: a medium date and the time of day
    without seconds, joined as the language joins them, e.g. ``6 sty 2026, 00:30`` or
    ``Jan 6, 2026, 12:30 AM``."""
    local = _local(value, timezone)
    date_text = dates.format_date(local.date(), "medium", locale=locale)
    time_text = dates.format_time(local, "short", locale=locale)
    # Babel joins date and time the same way in format_datetime.
    pattern = str(dates.get_datetime_format("medium", locale=locale)).replace("'", "")
    return pattern.replace("{1}", date_text).replace("{0}", time_text)


def format_clock(value: datetime, locale: Locale, timezone: tzinfo) -> str:
    """The time of day with seconds on a 24-hour clock, e.g. ``16:47:51``, for log lines."""
    return dates.format_time(_local(value, timezone), "HH:mm:ss", locale=locale)


def format_number(value: int | float | Decimal, locale: Locale) -> str:
    """A number with the locale's separators, e.g. ``1,234.5`` or ``1 234,5``."""
    return numbers.format_decimal(value, locale=locale)


def format_size(size: int, locale: Locale) -> str:
    """A file size in decimal units, e.g. ``512 byte``, ``1.5 kB``, ``12 MB`` (Polish: ``1,5 kB``).

    Below 1 kB the exact number of bytes; above, one decimal place below 10 units and none
    from 10 on. Raises ``ValueError`` for a negative size.
    """
    if size < 0:
        msg = f"negative size {size}"
        raise ValueError(msg)
    if size < 1_000:
        return units.format_unit(size, "digital-byte", "short", locale=locale)
    for unit, scale in _SIZE_UNITS:
        value = size / scale
        if value < 1_000 or unit == _SIZE_UNITS[-1][0]:
            break
    pattern = "#,##0.#" if value < 10 else "#,##0"
    return units.format_unit(value, unit, "short", format=pattern, locale=locale)


def format_duration(milliseconds: int, locale: Locale, length: DurationLength = "short") -> str:
    """A duration such as ``2 min 13 s`` (``long``: ``2 minutes, 13 seconds``).

    Shows days, hours, minutes and whole seconds that are not zero; below one second it shows
    milliseconds. Plural forms follow the language (``2 minuty``, ``5 minut``).
    Raises ``ValueError`` for a negative duration.
    """
    if milliseconds < 0:
        msg = f"negative duration {milliseconds} ms"
        raise ValueError(msg)
    if milliseconds < 1_000:
        return units.format_unit(milliseconds, "duration-millisecond", length, locale=locale)
    parts: list[str] = []
    rest = milliseconds
    for unit, size in _DURATION_UNITS:
        count, rest = divmod(rest, size)
        if count:
            parts.append(units.format_unit(count, unit, length, locale=locale))
    return lists.format_list(parts, style=_LIST_STYLES[length], locale=locale)


@jinja2.pass_context
def _datetime_filter(
    context: jinja2.runtime.Context, value: datetime, width: Width = "medium"
) -> str:
    localization = context_localization(context)
    return format_datetime(value, localization.locale, localization.timezone, width)


@jinja2.pass_context
def _timestamp_filter(context: jinja2.runtime.Context, value: datetime) -> str:
    localization = context_localization(context)
    return format_timestamp(value, localization.locale, localization.timezone)


@jinja2.pass_context
def _date_filter(context: jinja2.runtime.Context, value: datetime, width: Width = "medium") -> str:
    localization = context_localization(context)
    return format_date(value, localization.locale, localization.timezone, width)


@jinja2.pass_context
def _time_filter(context: jinja2.runtime.Context, value: datetime, width: Width = "short") -> str:
    localization = context_localization(context)
    return format_time(value, localization.locale, localization.timezone, width)


@jinja2.pass_context
def _number_filter(context: jinja2.runtime.Context, value: int | float | Decimal) -> str:
    return format_number(value, context_localization(context).locale)


@jinja2.pass_context
def _size_filter(context: jinja2.runtime.Context, size: int) -> str:
    return format_size(size, context_localization(context).locale)


@jinja2.pass_context
def _duration_filter(
    context: jinja2.runtime.Context, milliseconds: int, length: DurationLength = "short"
) -> str:
    return format_duration(milliseconds, context_localization(context).locale, length)


def install_formatting(env: jinja2.Environment) -> None:
    """Register the ``timestamp``, ``datetime``, ``date``, ``time``, ``number``, ``duration``
    and ``filesize`` filters."""
    env.filters["timestamp"] = _timestamp_filter
    env.filters["datetime"] = _datetime_filter
    env.filters["date"] = _date_filter
    env.filters["time"] = _time_filter
    env.filters["number"] = _number_filter
    env.filters["duration"] = _duration_filter
    env.filters["filesize"] = _size_filter
