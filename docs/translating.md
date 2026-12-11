# Translating Marten

The web UI is translated with gettext catalogs managed by [Babel](https://babel.pocoo.org/) (spec §10, ADR 0006). English is the source language: the message ids are the English texts written in the templates and the code.

Catalogs live in `src/marten/locales/<lang>/LC_MESSAGES/messages.po`. Every catalog present is a supported language: it appears in the language switcher and can be chosen through `Accept-Language` or `DEFAULT_LANGUAGE`. No code changes are needed to add one.

What is **not** translated: events and their message templates, the app's own logs, script output, HTTP API (webhook) responses and the content of `script.yaml` files.

## Commands

| Command | What it does |
| --- | --- |
| `make i18n` | Extract UI strings from `src/` into `build/messages.pot` and update every catalog |
| `make i18n-compile` | Compile the catalogs to `.mo` files (needed to run the app or the tests) |
| `make i18n-add lang=de` | Start a catalog for a new language |

Each has a `-docker` variant (`make i18n-docker`, …) that needs only Docker. `make check` compiles the catalogs before the tests; `make dev` compiles them before starting.

Neither `messages.pot` nor the `.mo` files are committed: the template is regenerated from the sources whenever needed, and the image build compiles the catalogs.

## Writing translatable UI text

- Templates: `{{ _("Sign in") }}` or `{% trans %}…{% endtrans %}`; for counts use `{% trans count=n %}{{ count }} run{% pluralize %}{{ count }} runs{% endtrans %}` or `ngettext`.
- Python: take the request's localization (`request_localization(request)` from `marten.web.i18n`) and call its `gettext` / `ngettext`. Never translate events, logs or API responses.
- Dates, times, durations and numbers: use the template filters `datetime`, `date`, `time`, `duration` (milliseconds) and `number`, or the functions in `marten.web.formatting`. They follow the active language and the configured `TZ`.
- A literal `%` in a translated string must be written as `%%`.

## Updating translations after changing UI text

1. Run `make i18n`. New messages appear with an empty `msgstr` in every catalog; removed ones are dropped.
2. Translate the new entries in every catalog except `en` (Poedit, a text editor or any gettext tool). Plural messages need one `msgstr[N]` per plural form of the language (Polish has three: `1 minuta`, `2 minuty`, `5 minut`).
3. Remove any `#, fuzzy` marks after checking the translation.
4. Run `make check`.

`make check` runs `tools/check_catalogs.py`, which fails when:

- a catalog is out of date with the sources (a UI string was added or removed without `make i18n`);
- an entry is untranslated or marked fuzzy;
- Babel's checks find an error, such as a placeholder that does not match the message id or a wrong number of plural forms.

### The English catalog

`en` is the source language, so its entries are left with an empty `msgstr`: gettext then shows the message id, which is already the English text. The checker accepts empty entries in `en` only; it still requires the catalog to be up to date and free of fuzzy entries. Fill in an English `msgstr` only to show a different text than the id.

## Adding a language

1. `make i18n-add lang=de` (use the catalog name Babel knows, e.g. `de`, `pt_BR`).
2. Translate every entry in `src/marten/locales/de/LC_MESSAGES/messages.po`. Check the `Plural-Forms` header Babel filled in.
3. Run `make check`. The language now appears in the switcher; the browser's `Accept-Language` `de-AT` also selects it.

## How the active language is chosen

First match wins:

1. the `marten_lang` cookie, set by the language switcher (a CSRF-protected POST to `/language`);
2. the browser's `Accept-Language` header, by weight, matching a catalog exactly or by its primary language (`pl-PL` → `pl`);
3. `DEFAULT_LANGUAGE` (default `en`). The app refuses to start if it has no catalog.

Unsupported values are ignored.
