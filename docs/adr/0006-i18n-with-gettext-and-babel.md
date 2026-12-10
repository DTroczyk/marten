# 6. Multilingual UI with gettext and Babel

Date: 2026-12-10

## Status

Accepted

## Context

The UI must be available in English and Polish from v0.1, and further languages must be addable later without code changes (spec §1, §10). The maintainer uses the panel in Polish; public users will mostly expect English.

Requirements that shape the choice:

- Polish has three plural forms (`1 uruchomienie`, `3 uruchomienia`, `5 uruchomień`); English has two. Messages with counts must be correct in both.
- Dates, times and numbers should be formatted the way speakers of each language expect.
- Templates are server-rendered Jinja2; there is no JS build step.
- Contributors should be able to translate with common tools (Poedit, Weblate, Crowdin) without reading Python.

Options considered:

1. **gettext catalogs with Babel** and the Jinja2 i18n extension. Industry standard; plural rules and locale data from CLDR; message extraction from Python and templates; `.po` files understood by every translation tool. Adds one dependency (`babel`).
2. **Own dictionaries in JSON or YAML** looked up by key. No new dependency, but plural rules, date and number formatting, extraction of new strings and detection of missing translations would all have to be written and maintained by us.
3. **Translations in the browser** (a JS i18n library). Conflicts with the no-build, server-rendered approach and would leave server-rendered fragments untranslated.

## Decision

Use gettext message catalogs managed with Babel (option 1).

- English is the source language; message ids are the English strings.
- Catalogs live in `src/marten/locales/<lang>/LC_MESSAGES/messages.po`. The set of supported languages is derived from the catalogs present.
- `.mo` files are compiled during the image build and before tests; they are not committed.
- The active language is resolved per request from the `marten_lang` cookie, then `Accept-Language`, then `DEFAULT_LANGUAGE`. A switcher on every page changes the cookie through a CSRF-protected POST.
- Only the UI is translated. Seq events, the app's logs, HTTP API responses and `script.yaml` content are not, because they are searched, parsed or written by the user.

## Consequences

- New dependency: `babel`.
- Every UI string must go through `gettext` / `ngettext`; this is enforced by review and by a check that fails on untranslated or fuzzy entries.
- Adding a language is a data-only change: a new `.po` file and its translations.
- Seq event names and message templates stay stable regardless of the UI language, so queries and dashboards keep working.
