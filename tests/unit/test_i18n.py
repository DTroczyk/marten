"""Tests for catalog loading, language resolution and translations in templates."""

from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from babel.messages.mofile import write_mo
from babel.messages.pofile import read_po
from starlette.requests import Request

from marten.config import ConfigurationError, load_settings
from marten.web.i18n import (
    LOCALES_DIR,
    CatalogError,
    I18n,
    load_catalogs,
    parse_accept_language,
    resolve_language,
    to_bcp47,
)
from marten.web.rendering import create_templates

UTC_ZONE = ZoneInfo("UTC")
POLISH_PO = """\
msgid ""
msgstr ""
"Language: pl\\n"
"Plural-Forms: nplurals=3; plural=(n==1 ? 0 : n%10>=2 && n%10<=4 && (n%100<10 || n%100>=20) "
"? 1 : 2);\\n"
"Content-Type: text/plain; charset=utf-8\\n"

msgid "Sign in"
msgstr "Zaloguj"

msgid "%(num)d minute"
msgid_plural "%(num)d minutes"
msgstr[0] "%(num)d minuta"
msgstr[1] "%(num)d minuty"
msgstr[2] "%(num)d minut"

msgid "%(count)s run"
msgid_plural "%(count)s runs"
msgstr[0] "%(count)s uruchomienie"
msgstr[1] "%(count)s uruchomienia"
msgstr[2] "%(count)s uruchomień"
"""
ENGLISH_PO = """\
msgid ""
msgstr ""
"Language: en\\n"
"Content-Type: text/plain; charset=utf-8\\n"

msgid "Sign in"
msgstr ""
"""


def write_catalog(locales: Path, language: str, po_text: str, *, compile_mo: bool = True) -> None:
    """Write ``<language>/LC_MESSAGES/messages.po`` and, by default, its compiled ``.mo``."""
    folder = locales / language / "LC_MESSAGES"
    folder.mkdir(parents=True)
    po_file = folder / "messages.po"
    po_file.write_text(po_text, encoding="utf-8")
    if compile_mo:
        with po_file.open("rb") as stream:
            catalog = read_po(stream, locale=language)
        with (folder / "messages.mo").open("wb") as stream:
            write_mo(stream, catalog)


@pytest.fixture
def locales(tmp_path: Path) -> Path:
    write_catalog(tmp_path, "en", ENGLISH_PO)
    write_catalog(tmp_path, "pl", POLISH_PO)
    return tmp_path


@pytest.fixture
def i18n(locales: Path) -> I18n:
    return I18n(load_catalogs(locales), "en", ZoneInfo("Europe/Warsaw"))


def make_request(i18n: I18n, headers: dict[str, str] | None = None) -> Request:
    """A bare request to an app whose state holds ``i18n``."""
    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    app = SimpleNamespace(state=SimpleNamespace(i18n=i18n))
    return Request(
        {"type": "http", "method": "GET", "path": "/", "headers": raw_headers, "app": app}
    )


# --- Accept-Language and resolution ------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, []),
        ("", []),
        ("pl", ["pl"]),
        ("pl-PL,pl;q=0.9,en-US;q=0.8,en;q=0.7", ["pl_pl", "pl", "en_us", "en"]),
        ("en;q=0.5, pl", ["pl", "en"]),
        ("de;q=0.8, fr;q=0.8, pl;q=0.9", ["pl", "de", "fr"]),
        ("pl;q=0, en", ["en"]),
        ("*, en;q=0.1", ["en"]),
        ("pl;q=abc, pl;q=2, de;level=1, en;Q=0.3", ["en"]),
        (" , ;q=1, EN-gb ", ["en_gb"]),
    ],
)
def test_parse_accept_language(header: str | None, expected: list[str]) -> None:
    assert parse_accept_language(header) == expected


def test_parse_accept_language_reads_a_bounded_number_of_entries() -> None:
    header = ",".join(["de"] * 100 + ["pl"])
    assert parse_accept_language(header) == ["de"] * 32


SUPPORTED = frozenset({"en", "pl", "pt_BR"})


@pytest.mark.parametrize(
    ("cookie", "header", "expected"),
    [
        ("pl", "en", "pl"),
        (None, "pl-PL,en;q=0.5", "pl"),
        (None, "de, pl;q=0.5", "pl"),
        (None, "de, fr", "en"),
        (None, None, "en"),
        ("de", "pl", "pl"),
        ("PL", None, "en"),
        ("../pl", None, "en"),
        ("", "pl", "pl"),
        (None, "pt-BR", "pt_BR"),
        (None, "PT-br", "pt_BR"),
        (None, "pt", "en"),
        ("pt_BR", None, "pt_BR"),
    ],
)
def test_resolve_language(cookie: str | None, header: str | None, expected: str) -> None:
    assert resolve_language(cookie, header, SUPPORTED, "en") == expected


def test_resolve_language_falls_back_to_default() -> None:
    assert resolve_language(None, "de", SUPPORTED, "pl") == "pl"


def test_to_bcp47() -> None:
    assert to_bcp47("pt_BR") == "pt-BR"
    assert to_bcp47("pl") == "pl"


# --- catalogs ----------------------------------------------------------------------------


def test_supported_languages_come_from_the_catalogs(locales: Path) -> None:
    write_catalog(locales, "de", ENGLISH_PO.replace("Language: en", "Language: de"))
    assert set(load_catalogs(locales)) == {"de", "en", "pl"}


def test_shipped_catalogs_are_english_and_polish() -> None:
    assert set(load_catalogs(LOCALES_DIR)) == {"en", "pl"}


def test_uncompiled_catalog_is_reported(locales: Path) -> None:
    write_catalog(locales, "de", ENGLISH_PO, compile_mo=False)
    with pytest.raises(CatalogError, match=r"make i18n-compile.*de/LC_MESSAGES/messages\.po"):
        load_catalogs(locales)


def test_folders_without_a_catalog_are_ignored(locales: Path) -> None:
    (locales / "fr" / "LC_MESSAGES").mkdir(parents=True)
    assert set(load_catalogs(locales)) == {"en", "pl"}


def test_default_language_needs_a_catalog(locales: Path) -> None:
    with pytest.raises(ConfigurationError, match="DEFAULT_LANGUAGE: no catalog for 'de'") as info:
        I18n(load_catalogs(locales), "de", UTC_ZONE)
    assert info.value.problems == ["DEFAULT_LANGUAGE: no catalog for 'de'; available: en, pl"]


def test_no_catalogs_at_all(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="available: none"):
        I18n(load_catalogs(tmp_path), "en", UTC_ZONE)


def test_languages_are_offered_in_their_own_names(i18n: I18n) -> None:
    assert [(o.code, o.name, o.html_lang) for o in i18n.options] == [
        ("en", "English", "en"),
        ("pl", "Polski", "pl"),
    ]
    assert i18n.languages == frozenset({"en", "pl"})


def test_english_falls_back_to_message_ids(i18n: I18n) -> None:
    english = i18n.localization("en")
    assert english.gettext("Sign in") == "Sign in"
    assert english.ngettext("%(num)d minute", "%(num)d minutes", 1) == "%(num)d minute"
    assert english.ngettext("%(num)d minute", "%(num)d minutes", 2) == "%(num)d minutes"


@pytest.mark.parametrize(
    ("count", "expected"),
    [
        (1, "1 minuta"),
        (2, "2 minuty"),
        (4, "4 minuty"),
        (5, "5 minut"),
        (12, "12 minut"),
        (22, "22 minuty"),
        (25, "25 minut"),
        (0, "0 minut"),
    ],
)
def test_polish_plural_forms(i18n: I18n, count: int, expected: str) -> None:
    polish = i18n.localization("pl")
    assert polish.ngettext("%(num)d minute", "%(num)d minutes", count) % {"num": count} == expected
    assert polish.gettext("Sign in") == "Zaloguj"
    assert polish.html_lang == "pl"
    assert polish.timezone == ZoneInfo("Europe/Warsaw")


def test_unknown_message_is_shown_as_written(i18n: I18n) -> None:
    assert i18n.localization("pl").gettext("Not in the catalog") == "Not in the catalog"


# --- per request -------------------------------------------------------------------------


def test_request_language_is_resolved_once(i18n: I18n) -> None:
    request = make_request(i18n, {"Accept-Language": "pl-PL"})
    first = i18n.for_request(request)
    assert first.language == "pl"
    assert request.state.localization is first
    assert i18n.for_request(request) is first


def test_request_cookie_wins_over_header(i18n: I18n) -> None:
    request = make_request(i18n, {"Accept-Language": "pl", "Cookie": "marten_lang=en"})
    assert i18n.for_request(request).language == "en"


def test_from_settings_uses_default_language_and_timezone(
    env: pytest.MonkeyPatch, locales: Path
) -> None:
    env.setenv("DEFAULT_LANGUAGE", "pl")
    env.setenv("TZ", "Europe/Warsaw")
    i18n = I18n.from_settings(load_settings(), locales)
    assert i18n.default_language == "pl"
    assert i18n.for_request(make_request(i18n)).timezone == ZoneInfo("Europe/Warsaw")


# --- templates ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("language", "count", "expected"),
    [
        ("pl", 1, "Zaloguj: 1 uruchomienie"),
        ("pl", 3, "Zaloguj: 3 uruchomienia"),
        ("pl", 5, "Zaloguj: 5 uruchomień"),
        ("en", 1, "Sign in: 1 run"),
        ("en", 5, "Sign in: 5 runs"),
    ],
)
def test_templates_translate_for_the_request(
    i18n: I18n, language: str, count: int, expected: str
) -> None:
    template = create_templates().env.from_string(
        "{{ _('Sign in') }}: {% trans count=n %}{{ count }} run{% pluralize %}"
        "{{ count }} runs{% endtrans %}"
    )
    request = make_request(i18n, {"Cookie": f"marten_lang={language}"})
    assert template.render(request=request, n=count) == expected


def test_template_ngettext_fills_in_the_count(i18n: I18n) -> None:
    template = create_templates().env.from_string(
        "{{ ngettext('%(num)d minute', '%(num)d minutes', n) }}"
    )
    request = make_request(i18n, {"Cookie": "marten_lang=pl"})
    assert template.render(request=request, n=5) == "5 minut"


def test_template_translations_escape_variables(i18n: I18n) -> None:
    template = create_templates().env.from_string(
        "{% trans name=value %}Hello {{ name }}{% endtrans %}"
    )
    request = make_request(i18n)
    assert template.render(request=request, value="<b>") == "Hello &lt;b&gt;"
