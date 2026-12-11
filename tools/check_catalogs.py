#!/usr/bin/env python3
"""Fail when a UI catalog is out of date, untranslated, fuzzy or invalid (spec §10).

Every ``<lang>/LC_MESSAGES/messages.po`` under the locales directory must:

- contain exactly the messages found in the sources (run ``make i18n`` when it does not);
- have no fuzzy entries and no errors found by Babel's checks (placeholders, plural forms);
- translate every message, except in the source-language catalog (English), where an empty
  translation means "same as the message id" and gettext falls back to it.

Usage: python tools/check_catalogs.py [--locales DIR] [--sources DIR] [--mapping FILE]
"""

import argparse
import sys
from collections.abc import Iterable
from pathlib import Path

from babel.messages.catalog import Catalog, Message
from babel.messages.extract import extract_from_dir
from babel.messages.frontend import parse_mapping_cfg
from babel.messages.pofile import PoFileError, read_po

ROOT = Path(__file__).resolve().parent.parent
SOURCE_LANGUAGE = "en"
DOMAIN = "messages"
MAX_LISTED = 5

type MessageKey = tuple[str | tuple[str, ...], str | None]


def _key(message_id: str | Iterable[str], context: str | None) -> MessageKey:
    """A comparable key: the message id (singular and plural for plural messages) and context."""
    return (message_id if isinstance(message_id, str) else tuple(message_id), context)


def extract_keys(sources: Path, mapping: Path) -> set[MessageKey]:
    """The messages that ``pybabel extract -F mapping sources`` would write to the template."""
    with mapping.open(encoding="utf-8") as stream:
        # Babel leaves this function unannotated.
        method_map, options_map = parse_mapping_cfg(  # type: ignore[no-untyped-call]
            stream, filename=str(mapping)
        )
    return {
        _key(message, context)
        for _, _, message, _, context in extract_from_dir(str(sources), method_map, options_map)
    }


def _translated(message: Message) -> bool:
    """Whether every form of ``message`` (one, or one per plural form) has a translation."""
    if message.string is None:
        return False
    strings = [message.string] if isinstance(message.string, str) else list(message.string)
    return all(strings)


def _describe(keys: Iterable[MessageKey]) -> str:
    ids = sorted(repr(key[0] if isinstance(key[0], str) else key[0][0]) for key in keys)
    more = f" and {len(ids) - MAX_LISTED} more" if len(ids) > MAX_LISTED else ""
    return ", ".join(ids[:MAX_LISTED]) + more


def check_catalog(path: Path, language: str, expected: set[MessageKey]) -> list[str]:
    """Return the problems of one ``.po`` file; an empty list means it is fine."""
    try:
        with path.open("rb") as stream:
            catalog: Catalog = read_po(stream, locale=language, abort_invalid=True)
    except (PoFileError, ValueError) as exc:
        return [f"cannot be read: {exc}"]
    messages = [message for message in catalog if message.id]
    present = {_key(message.id, message.context) for message in messages}
    problems: list[str] = []
    if missing := expected - present:
        problems.append(f"missing messages (run `make i18n`): {_describe(missing)}")
    if stale := present - expected:
        problems.append(f"messages no longer in the sources (run `make i18n`): {_describe(stale)}")
    if catalog.fuzzy:
        problems.append("the catalog header is marked fuzzy")
    if fuzzy := [message for message in messages if message.fuzzy]:
        keys = (_key(message.id, message.context) for message in fuzzy)
        problems.append(f"fuzzy entries: {_describe(keys)}")
    if language != SOURCE_LANGUAGE:
        untranslated = [message for message in messages if not _translated(message)]
        if untranslated:
            keys = (_key(message.id, message.context) for message in untranslated)
            problems.append(f"untranslated entries: {_describe(keys)}")
    for message, errors in catalog.check():
        problems.extend(f"{message.id!r}: {error}" for error in errors)
    return problems


def check_catalogs(locales: Path, sources: Path, mapping: Path) -> list[str]:
    """Return every problem of every catalog under ``locales``, one line each."""
    catalogs = sorted(locales.glob(f"*/LC_MESSAGES/{DOMAIN}.po"))
    if not any(path.parent.parent.name == SOURCE_LANGUAGE for path in catalogs):
        return [f"{locales}: no catalog for the source language {SOURCE_LANGUAGE!r}"]
    expected = extract_keys(sources, mapping)
    return [
        f"{path}: {problem}"
        for path in catalogs
        for problem in check_catalog(path, path.parent.parent.name, expected)
    ]


def main(argv: list[str] | None = None) -> int:
    """Check the catalogs; print each problem and return 1 if there are any."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--locales", type=Path, default=ROOT / "src" / "marten" / "locales")
    parser.add_argument("--sources", type=Path, default=ROOT / "src")
    parser.add_argument("--mapping", type=Path, default=ROOT / "babel.cfg")
    args = parser.parse_args(argv)
    problems = check_catalogs(args.locales, args.sources, args.mapping)
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        return 1
    print("catalogs are complete and up to date")
    return 0


if __name__ == "__main__":
    sys.exit(main())
