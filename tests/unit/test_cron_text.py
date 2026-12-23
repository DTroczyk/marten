"""Tests for cron expressions described in words."""

from zoneinfo import ZoneInfo

import pytest

from marten.web.cron_text import describe_cron
from marten.web.i18n import LOCALES_DIR, I18n, Localization, load_catalogs


@pytest.fixture(scope="module")
def i18n() -> I18n:
    return I18n(load_catalogs(LOCALES_DIR), "en", ZoneInfo("Europe/Warsaw"))


@pytest.fixture
def en(i18n: I18n) -> Localization:
    return i18n.localization("en")


@pytest.fixture
def pl(i18n: I18n) -> Localization:
    return i18n.localization("pl")


@pytest.mark.parametrize(
    ("expression", "english", "polish"),
    [
        ("* * * * *", "every minute", "co minutę"),
        ("*/1 * * * *", "every minute", "co minutę"),
        ("*/5 * * * *", "every 5 minutes", "co 5 minut"),
        ("*/2 * * * *", "every 2 minutes", "co 2 minuty"),
        ("*/30 * * * *", "every 30 minutes", "co 30 minut"),
        ("5 * * * *", "every hour at minute 05", "co godzinę w minucie 05"),
        ("0 1 * * *", "every day at 1:00\u202fAM", "codziennie o 01:00"),
        ("30 14 * * *", "every day at 2:30\u202fPM", "codziennie o 14:30"),
        ("0 7 * * 1-5", "on weekdays at 7:00\u202fAM", "w dni robocze o 07:00"),
        ("0 7 * * mon-fri", "on weekdays at 7:00\u202fAM", "w dni robocze o 07:00"),
        ("0 7 * * 0-6", "every day at 7:00\u202fAM", "codziennie o 07:00"),
        (
            "30 7 * * 1",
            "every week on Monday at 7:30\u202fAM",
            "co tydzień (poniedziałek) o 07:30",
        ),
        (
            "0 9 * * 0,3,6",
            "every week on Wednesday, Saturday, and Sunday at 9:00\u202fAM",
            "co tydzień (środa, sobota i niedziela) o 09:00",
        ),
        ("0 9 * * 7", "every week on Sunday at 9:00\u202fAM", "co tydzień (niedziela) o 09:00"),
        (
            "15 3 1 * *",
            "every month on day 1 at 3:15\u202fAM",
            "co miesiąc, 1. dnia o 03:15",
        ),
        ("0 6 28 * *", "every month on day 28 at 6:00\u202fAM", "co miesiąc, 28. dnia o 06:00"),
        ("@daily", "every day at 12:00\u202fAM", "codziennie o 00:00"),
        ("@hourly", "every hour at minute 00", "co godzinę w minucie 00"),
    ],
)
def test_common_forms_are_described(
    expression: str, english: str, polish: str, en: Localization, pl: Localization
) -> None:
    assert describe_cron(expression, en) == english
    assert describe_cron(expression, pl) == polish


@pytest.mark.parametrize(
    "expression",
    [
        "*/15 9-17 * * 1-5",
        "0 */2 * * *",
        "0 1,13 * * *",
        "0 1 * 6 *",
        "0 1 1 * 1",
        "0 1 1-7 * *",
        "*/7,30 * * * *",
        "*/0 * * * *",
        "*/7 * * * *",
        "*/45 * * * *",
        "*/59 * * * *",
        "0 1 29 * *",
        "0 1 31 * *",
        "0 1 \u0663 * *",
        "60 1 * * *",
        "0 24 * * *",
        "0 1 32 * *",
        "0 1 * * 8",
        "0 1 * * 5-1",
        "0 1 * * */2",
        "0 1 * * MON#1",
        "0 0 1 1 * 2027",
        "@reboot",
        "",
    ],
)
def test_other_forms_have_no_description(expression: str, en: Localization) -> None:
    assert describe_cron(expression, en) is None
