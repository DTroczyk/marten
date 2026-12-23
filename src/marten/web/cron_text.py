"""Cron expressions described in words for the active language, e.g. "every day at 01:00".

Only common forms are described: every minute or every N minutes (N dividing 60), every
hour at a minute, every day, on weekdays, on chosen days of the week and on a day of the
month from 1 to 28 at a time. Anything else (ranges of hours, steps other than minutes,
several values, ...) gets no description and the UI shows the expression alone. Times are
formatted with Babel.
"""

from datetime import time

import jinja2
from babel import dates, lists

from marten.web.i18n import Localization, context_localization

_MACROS = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
_DAY_NAMES = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_WEEKDAYS = frozenset(range(1, 6))


def _number(text: str, low: int, high: int) -> int | None:
    """``text`` as a whole number from ``low`` to ``high``, else ``None``."""
    if not (text.isascii() and text.isdigit()):
        return None
    value = int(text)
    return value if low <= value <= high else None


def _day_of_week(text: str) -> int | None:
    """A cron day of the week: ``0`` to ``7`` (both Sunday) or a name such as ``mon``."""
    name = text.lower()
    if name in _DAY_NAMES:
        return _DAY_NAMES.index(name)
    return _number(text, 0, 7)


def _days_of_week(field: str) -> list[int] | None:
    """The days of a day-of-week field made of days and ranges (``1-5``, ``mon,wed``),
    as 0 (Sunday) to 6 in week order from Monday, else ``None``."""
    days: set[int] = set()
    for part in field.split(","):
        first, dash, last = part.partition("-")
        start = _day_of_week(first)
        end = _day_of_week(last) if dash else start
        if start is None or end is None:
            return None
        if end < start:
            return None
        days.update(day % 7 for day in range(start, end + 1))
    return sorted(days, key=lambda day: (day - 1) % 7)


def _at_time(hour: int, minute: int, localization: Localization) -> str:
    return dates.format_time(time(hour, minute), "short", locale=localization.locale)


def _day_names(days: list[int], localization: Localization) -> str:
    """The names of ``days`` (0 is Sunday) joined as a list in the language."""
    names = localization.locale.days["stand-alone"]["wide"]
    # Babel numbers the days from Monday (0) to Sunday (6).
    return lists.format_list([names[(day - 1) % 7] for day in days], locale=localization.locale)


def describe_cron(expression: str, localization: Localization) -> str | None:
    """``expression`` in words, or ``None`` when it is not one of the common forms."""
    fields = _MACROS.get(expression.strip().lower(), expression).split()
    if len(fields) != 5:
        return None
    minute_field, hour_field, day_field, month_field, week_field = fields
    if month_field != "*":
        return None
    if (hour_field, day_field, week_field) == ("*", "*", "*"):
        return _describe_minutes(minute_field, localization)
    minute = _number(minute_field, 0, 59)
    hour = _number(hour_field, 0, 23)
    if minute is None or hour is None:
        return None
    at = _at_time(hour, minute, localization)
    if (day_field, week_field) == ("*", "*"):
        return localization.gettext("every day at %(time)s") % {"time": at}
    if day_field == "*":
        days = _days_of_week(week_field)
        if days is None:
            return None
        if len(days) == len(_DAY_NAMES):
            return localization.gettext("every day at %(time)s") % {"time": at}
        if set(days) == _WEEKDAYS:
            return localization.gettext("on weekdays at %(time)s") % {"time": at}
        names = _day_names(days, localization)
        return localization.gettext("every week on %(days)s at %(time)s") % {
            "days": names,
            "time": at,
        }
    # Days 29 to 31 are skipped in shorter months, so "every month" would not be true.
    day = _number(day_field, 1, 28)
    if day is None or week_field != "*":
        return None
    return localization.gettext("every month on day %(day)s at %(time)s") % {
        "day": day,
        "time": at,
    }


def _describe_minutes(minute_field: str, localization: Localization) -> str | None:
    """Expressions that run every hour: every minute, every N minutes or at a minute."""
    if minute_field == "*":
        return localization.gettext("every minute")
    if minute_field.startswith("*/"):
        step = _number(minute_field[2:], 1, 59)
        # Steps restart at every hour: */45 runs at :00 and :45, not every 45 minutes.
        if step is None or 60 % step:
            return None
        if step == 1:
            return localization.gettext("every minute")
        return localization.ngettext("every %(num)s minute", "every %(num)s minutes", step) % {
            "num": step
        }
    minute = _number(minute_field, 0, 59)
    if minute is None:
        return None
    return localization.gettext("every hour at minute %(minute)s") % {"minute": f"{minute:02d}"}


@jinja2.pass_context
def _cron_text_filter(context: jinja2.runtime.Context, expression: str) -> str | None:
    return describe_cron(expression, context_localization(context))


def install_cron_text(env: jinja2.Environment) -> None:
    """Register the ``cron_text`` filter: an expression in words, or ``None``."""
    env.filters["cron_text"] = _cron_text_filter
