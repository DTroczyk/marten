"""UI translations (spec §10): catalogs, the language of each request and Jinja2 glue.

Catalogs live in ``src/marten/locales/<lang>/LC_MESSAGES/messages.po``; the supported
languages are the catalogs present. Compiled ``.mo`` files are loaded once at startup.
English is the source language: message ids are the English texts.
"""

import gettext
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

import jinja2
from babel import Locale
from babel.support import Translations
from starlette.requests import HTTPConnection

from marten.config import ConfigurationError, Settings

LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"
DOMAIN = "messages"
LANGUAGE_COOKIE = "marten_lang"
MAX_ACCEPT_LANGUAGE_ITEMS = 32
"""Only this many entries of ``Accept-Language`` are considered."""


class CatalogError(Exception):
    """Raised when a catalog has no compiled ``.mo`` file next to its ``.po`` file."""


@dataclass(frozen=True)
class LanguageOption:
    """A language offered by the switcher, named in its own language."""

    code: str
    name: str
    html_lang: str


@dataclass(frozen=True)
class Localization:
    """Everything needed to show the UI in one language and the configured time zone."""

    language: str
    translations: gettext.NullTranslations
    locale: Locale
    timezone: ZoneInfo

    @property
    def html_lang(self) -> str:
        """The language as a BCP 47 tag for ``<html lang>``, e.g. ``pt-BR`` for ``pt_BR``."""
        return to_bcp47(self.language)

    def gettext(self, message: str) -> str:
        """Translate ``message``."""
        return self.translations.gettext(message)

    def ngettext(self, singular: str, plural: str, n: int) -> str:
        """Translate a message with a count, using the language's plural rules."""
        return self.translations.ngettext(singular, plural, n)


def to_bcp47(language: str) -> str:
    """Turn a catalog name such as ``pt_BR`` into a BCP 47 tag such as ``pt-BR``."""
    return language.replace("_", "-")


def load_catalogs(directory: Path = LOCALES_DIR) -> dict[str, gettext.NullTranslations]:
    """Load the compiled catalog of every language that has a ``.po`` file in ``directory``.

    Raises :class:`CatalogError` naming every catalog that has not been compiled.
    """
    catalogs: dict[str, gettext.NullTranslations] = {}
    missing: list[str] = []
    for po_file in sorted(directory.glob(f"*/LC_MESSAGES/{DOMAIN}.po")):
        mo_file = po_file.with_suffix(".mo")
        if not mo_file.is_file():
            missing.append(str(po_file))
            continue
        with mo_file.open("rb") as stream:
            catalogs[po_file.parent.parent.name] = Translations(stream, domain=DOMAIN)
    if missing:
        msg = "catalogs not compiled (run `make i18n-compile`): " + ", ".join(missing)
        raise CatalogError(msg)
    return catalogs


def parse_accept_language(header: str | None) -> list[str]:
    """Return the language tags of an ``Accept-Language`` header, most preferred first.

    Tags are lower-cased with ``_`` as separator (``pl-PL`` becomes ``pl_pl``). Entries with
    ``q=0``, an invalid weight, or the wildcard ``*`` are dropped; equal weights keep their order.
    """
    if not header:
        return []
    weighted: list[tuple[float, str]] = []
    for item in header.split(",")[:MAX_ACCEPT_LANGUAGE_ITEMS]:
        tag, _, parameters = item.strip().partition(";")
        tag = tag.strip().lower().replace("-", "_")
        if not tag or tag == "*":
            continue
        weight = _quality(parameters)
        if weight is not None and weight > 0:
            weighted.append((weight, tag))
    weighted.sort(key=lambda entry: entry[0], reverse=True)
    return [tag for _, tag in weighted]


def _quality(parameters: str) -> float | None:
    """The ``q`` weight of an ``Accept-Language`` entry (default 1), ``None`` if invalid."""
    name, _, value = parameters.strip().partition("=")
    if not name:
        return 1.0
    if name.strip().lower() != "q":
        return None
    try:
        weight = float(value.strip())
    except ValueError:
        return None
    return weight if 0 <= weight <= 1 else None


def resolve_language(
    cookie: str | None, accept_language: str | None, supported: Collection[str], default: str
) -> str:
    """Pick the UI language: the cookie, else ``Accept-Language``, else ``default``.

    Only values in ``supported`` (catalog names such as ``pl`` or ``pt_BR``) are used. A header
    tag matches a catalog case-insensitively, or by its primary language (``pl-PL`` → ``pl``).
    """
    if cookie is not None and cookie in supported:
        return cookie
    by_lower_name = {language.lower(): language for language in supported}
    for tag in parse_accept_language(accept_language):
        match = by_lower_name.get(tag) or by_lower_name.get(tag.partition("_")[0])
        if match is not None:
            return match
    return default


class I18n:
    """The loaded catalogs and the rules for choosing a request's language; on ``app.state``."""

    def __init__(
        self,
        catalogs: Mapping[str, gettext.NullTranslations],
        default_language: str,
        timezone: ZoneInfo,
    ) -> None:
        """Raise :class:`ConfigurationError` when ``default_language`` has no catalog."""
        if default_language not in catalogs:
            available = ", ".join(sorted(catalogs)) or "none"
            raise ConfigurationError(
                [f"DEFAULT_LANGUAGE: no catalog for {default_language!r}; available: {available}"]
            )
        self.default_language = default_language
        self._localizations = {
            language: Localization(language, translations, Locale.parse(language), timezone)
            for language, translations in catalogs.items()
        }
        self.options = tuple(
            LanguageOption(language, _own_name(localization.locale), to_bcp47(language))
            for language, localization in sorted(self._localizations.items())
        )

    @classmethod
    def from_settings(cls, settings: Settings, directory: Path = LOCALES_DIR) -> "I18n":
        """Load the catalogs from ``directory`` for the configured default language and TZ."""
        return cls(load_catalogs(directory), settings.default_language, settings.timezone)

    @property
    def languages(self) -> frozenset[str]:
        """Names of the supported languages, e.g. ``{"en", "pl"}``."""
        return frozenset(self._localizations)

    def localization(self, language: str) -> Localization:
        """The localization of a supported ``language``."""
        return self._localizations[language]

    def for_request(self, connection: HTTPConnection) -> Localization:
        """The localization of a request; resolved once and cached on the request state."""
        if hasattr(connection.state, "localization"):
            cached: Localization = connection.state.localization
            return cached
        language = resolve_language(
            connection.cookies.get(LANGUAGE_COOKIE),
            connection.headers.get("accept-language"),
            self.languages,
            self.default_language,
        )
        localization = self._localizations[language]
        connection.state.localization = localization
        return localization


def _own_name(locale: Locale) -> str:
    """The name of a language in that language, capitalised for a menu (``Polski``)."""
    name = locale.get_display_name(locale) or str(locale)
    return name[:1].upper() + name[1:]


def request_localization(connection: HTTPConnection) -> Localization:
    """The localization of a request, from the app's :class:`I18n`."""
    i18n: I18n = connection.app.state.i18n
    return i18n.for_request(connection)


def context_localization(context: jinja2.runtime.Context) -> Localization:
    """The localization of the request a template is rendered for."""
    return request_localization(context["request"])


@jinja2.pass_context
def _gettext(context: jinja2.runtime.Context, message: str) -> str:
    return context_localization(context).gettext(message)


@jinja2.pass_context
def _ngettext(context: jinja2.runtime.Context, singular: str, plural: str, n: int) -> str:
    return context_localization(context).ngettext(singular, plural, n)


def install_translations(env: jinja2.Environment) -> None:
    """Enable ``{% trans %}``, ``_()``, ``gettext()`` and ``ngettext()`` in templates.

    The callables read the translations of the request being rendered, so nothing global
    changes between requests. ``{% trans %}`` blocks are whitespace-trimmed.
    """
    env.add_extension("jinja2.ext.i18n")
    env.policies["ext.i18n.trimmed"] = True
    # The i18n extension adds this method to the environment at runtime.
    env.install_gettext_callables(  # type: ignore[attr-defined]
        _gettext, _ngettext, newstyle=True
    )
