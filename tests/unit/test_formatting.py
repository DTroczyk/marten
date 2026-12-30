"""Tests for locale- and timezone-aware formatting of dates, times, durations and numbers."""

from collections.abc import Callable
from datetime import UTC, datetime, tzinfo
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from babel import Locale
from starlette.requests import Request

from marten.web.formatting import (
    format_clock,
    format_date,
    format_datetime,
    format_duration,
    format_number,
    format_size,
    format_time,
    format_timestamp,
)
from marten.web.i18n import LOCALES_DIR, I18n, load_catalogs
from marten.web.rendering import create_templates

EN = Locale.parse("en")
PL = Locale.parse("pl")
WARSAW = ZoneInfo("Europe/Warsaw")
# 23:30 UTC is already the next day in Warsaw (UTC+1 in winter).
LATE_EVENING_UTC = datetime(2026, 1, 5, 23, 30, 15, tzinfo=UTC)
MINUTE = 60_000
HOUR = 60 * MINUTE


def test_datetime_is_shown_in_the_configured_timezone() -> None:
    assert format_datetime(LATE_EVENING_UTC, PL, WARSAW) == "6 sty 2026, 00:30:15"
    assert format_datetime(LATE_EVENING_UTC, EN, WARSAW) == "Jan 6, 2026, 12:30:15\u202fAM"
    assert format_datetime(LATE_EVENING_UTC, EN, ZoneInfo("UTC")) == (
        "Jan 5, 2026, 11:30:15\u202fPM"
    )


def test_datetime_width() -> None:
    assert format_datetime(LATE_EVENING_UTC, PL, WARSAW, "short") == "6.01.2026, 00:30"


def test_timestamp_is_a_medium_date_and_a_time_without_seconds() -> None:
    assert format_timestamp(LATE_EVENING_UTC, PL, WARSAW) == "6 sty 2026, 00:30"
    assert format_timestamp(LATE_EVENING_UTC, EN, WARSAW) == "Jan 6, 2026, 12:30\u202fAM"


def test_clock_has_seconds_on_a_24_hour_clock_in_every_language() -> None:
    assert format_clock(LATE_EVENING_UTC, PL, WARSAW) == "00:30:15"
    assert format_clock(LATE_EVENING_UTC, EN, WARSAW) == "00:30:15"


def test_date_is_the_local_calendar_day() -> None:
    assert format_date(LATE_EVENING_UTC, PL, WARSAW) == "6 sty 2026"
    assert format_date(LATE_EVENING_UTC, EN, ZoneInfo("UTC")) == "Jan 5, 2026"
    assert format_date(LATE_EVENING_UTC, PL, WARSAW, "long") == "6 stycznia 2026"


def test_time_of_day() -> None:
    assert format_time(LATE_EVENING_UTC, PL, WARSAW) == "00:30"
    assert format_time(LATE_EVENING_UTC, EN, WARSAW) == "12:30\u202fAM"
    assert format_time(LATE_EVENING_UTC, PL, WARSAW, "medium") == "00:30:15"


def test_summer_time_is_applied() -> None:
    summer = datetime(2026, 7, 1, 12, 0, tzinfo=UTC)
    assert format_time(summer, PL, WARSAW) == "14:00"


@pytest.mark.parametrize(
    "formatter", [format_datetime, format_date, format_time, format_timestamp, format_clock]
)
def test_naive_datetimes_are_rejected(formatter: Callable[[datetime, Locale, tzinfo], str]) -> None:
    with pytest.raises(ValueError, match="naive datetime"):
        formatter(datetime(2026, 1, 5, 12, 0), PL, WARSAW)


@pytest.mark.parametrize(
    ("value", "locale", "expected"),
    [
        (1234.5, EN, "1,234.5"),
        (1234.5, PL, "1\xa0234,5"),
        (12345, PL, "12\xa0345"),
        (Decimal("0.25"), PL, "0,25"),
        (7, EN, "7"),
    ],
)
def test_numbers(value: int | float | Decimal, locale: Locale, expected: str) -> None:
    assert format_number(value, locale) == expected


@pytest.mark.parametrize(
    ("milliseconds", "locale", "expected"),
    [
        (0, EN, "0 ms"),
        (450, EN, "450 ms"),
        (999, PL, "999 ms"),
        (1_000, EN, "1 sec"),
        (2 * MINUTE + 13_000, EN, "2 min 13 sec"),
        (2 * MINUTE + 13_999, EN, "2 min 13 sec"),
        (2 * MINUTE + 13_000, PL, "2 min i 13 sek."),
        (HOUR + 5_000, EN, "1 hr 5 sec"),
        (3 * HOUR + 2 * MINUTE + 1_000, PL, "3 godz., 2 min i 1 sek."),
        (2 * 24 * HOUR + HOUR, EN, "2 days 1 hr"),
        (5 * MINUTE, PL, "5 min"),
    ],
)
def test_short_durations(milliseconds: int, locale: Locale, expected: str) -> None:
    assert format_duration(milliseconds, locale) == expected


@pytest.mark.parametrize(
    ("milliseconds", "expected"),
    [
        (1 * MINUTE, "1 minuta"),
        (2 * MINUTE, "2 minuty"),
        (4 * MINUTE, "4 minuty"),
        (5 * MINUTE, "5 minut"),
        (12 * MINUTE, "12 minut"),
        (22 * MINUTE, "22 minuty"),
        (2 * MINUTE + 13_000, "2 minuty i 13 sekund"),
        (MINUTE + 1_000, "1 minuta i 1 sekunda"),
    ],
)
def test_long_durations_use_polish_plural_forms(milliseconds: int, expected: str) -> None:
    assert format_duration(milliseconds, PL, "long") == expected


def test_long_durations_in_english() -> None:
    assert format_duration(2 * MINUTE + 13_000, EN, "long") == "2 minutes, 13 seconds"


def test_negative_duration_is_rejected() -> None:
    with pytest.raises(ValueError, match="negative duration"):
        format_duration(-1, EN)


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        (
            "pl",
            "6 sty 2026, 00:30|6 sty 2026, 00:30:15|6 sty 2026|00:30"
            "|1\xa0234,5|2 min i 13 sek.|2 minuty",
        ),
        (
            "en",
            "Jan 6, 2026, 12:30\u202fAM|Jan 6, 2026, 12:30:15\u202fAM|Jan 6, 2026"
            "|12:30\u202fAM"
            "|1,234.5|2 min 13 sec|2 minutes",
        ),
    ],
)
def test_template_filters_use_the_request_localization(language: str, expected: str) -> None:
    i18n = I18n(load_catalogs(LOCALES_DIR), "en", WARSAW)
    app = SimpleNamespace(state=SimpleNamespace(i18n=i18n))
    cookie = (b"cookie", f"marten_lang={language}".encode())
    request = Request({"type": "http", "method": "GET", "headers": [cookie], "app": app})
    template = create_templates().env.from_string(
        "{{ at | timestamp }}|{{ at | datetime }}|{{ at | date }}|{{ at | time }}"
        "|{{ n | number }}"
        "|{{ ms | duration }}|{{ 120000 | duration('long') }}"
    )
    rendered = template.render(request=request, at=LATE_EVENING_UTC, n=1234.5, ms=133_000)
    assert rendered == expected


@pytest.mark.parametrize(
    ("size", "locale", "expected"),
    [
        (0, EN, "0 byte"),
        (999, EN, "999 byte"),
        (1_000, EN, "1 kB"),
        (1_500, EN, "1.5 kB"),
        (1_500, PL, "1,5 kB"),
        (12_345, EN, "12 kB"),
        (999_400, EN, "999 kB"),
        (2_500_000, EN, "2.5 MB"),
        (3_000_000_000, EN, "3 GB"),
        (5_000_000_000_000, EN, "5,000 GB"),
    ],
)
def test_file_sizes(size: int, locale: Locale, expected: str) -> None:
    assert format_size(size, locale) == expected


def test_negative_size_is_rejected() -> None:
    with pytest.raises(ValueError, match="negative size"):
        format_size(-1, EN)
