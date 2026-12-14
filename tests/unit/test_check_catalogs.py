"""Tests for tools/check_catalogs.py, run as `make check` runs it."""

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
CHECKER = ROOT / "tools" / "check_catalogs.py"
MAPPING = """\
[python: **.py]

[jinja2: **.html]
extensions = jinja2.ext.i18n
trimmed = true
"""
HEADER = """\
msgid ""
msgstr ""
"Language: {language}\\n"
"Content-Type: text/plain; charset=utf-8\\n"
{plural}
"""
POLISH_PLURALS = (
    '"Plural-Forms: nplurals=3; plural=(n==1 ? 0 : n%10>=2 && n%10<=4 && '
    '(n%100<10 || n%100>=20) ? 1 : 2);\\n"'
)
ENGLISH = """
msgid "Sign in"
msgstr ""

msgid "%(num)s run"
msgid_plural "%(num)s runs"
msgstr[0] ""
msgstr[1] ""
"""
POLISH = """
msgid "Sign in"
msgstr "Zaloguj"

msgid "%(num)s run"
msgid_plural "%(num)s runs"
msgstr[0] "%(num)s uruchomienie"
msgstr[1] "%(num)s uruchomienia"
msgstr[2] "%(num)s uruchomień"
"""


def write_po(project: Path, language: str, body: str) -> Path:
    folder = project / "locales" / language / "LC_MESSAGES"
    folder.mkdir(parents=True, exist_ok=True)
    plural = POLISH_PLURALS if language == "pl" else ""
    path = folder / "messages.po"
    path.write_text(HEADER.format(language=language, plural=plural) + body, encoding="utf-8")
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """Sources with two UI strings and complete English and Polish catalogs."""
    sources = tmp_path / "src"
    sources.mkdir()
    (sources / "page.html").write_text(
        "<h1>{{ _('Sign in') }}</h1>\n"
        "{% trans num=n %}{{ num }} run{% pluralize %}{{ num }} runs{% endtrans %}\n",
        encoding="utf-8",
    )
    (sources / "code.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "babel.cfg").write_text(MAPPING, encoding="utf-8")
    write_po(tmp_path, "en", ENGLISH)
    write_po(tmp_path, "pl", POLISH)
    return tmp_path


def run_checker(project: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603  # fixed arguments, test-only
        [
            sys.executable,
            str(CHECKER),
            "--locales",
            str(project / "locales"),
            "--sources",
            str(project / "src"),
            "--mapping",
            str(project / "babel.cfg"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_complete_catalogs_pass(project: Path) -> None:
    result = run_checker(project)
    assert result.returncode == 0, result.stderr
    assert "up to date" in result.stdout


def test_shipped_catalogs_pass() -> None:
    result = subprocess.run(  # noqa: S603  # fixed arguments, test-only
        [sys.executable, str(CHECKER)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr


def test_untranslated_entry_fails(project: Path) -> None:
    write_po(project, "pl", POLISH.replace('"Zaloguj"', '""'))
    result = run_checker(project)
    assert result.returncode == 1
    assert "pl/LC_MESSAGES/messages.po: untranslated entries: 'Sign in'" in result.stderr


def test_missing_plural_form_fails(project: Path) -> None:
    write_po(project, "pl", POLISH.replace('"%(num)s uruchomień"', '""'))
    result = run_checker(project)
    assert result.returncode == 1
    assert "untranslated entries: '%(num)s run'" in result.stderr


def test_fuzzy_entry_fails(project: Path) -> None:
    write_po(project, "pl", POLISH.replace('msgid "Sign in"', '#, fuzzy\nmsgid "Sign in"'))
    result = run_checker(project)
    assert result.returncode == 1
    assert "fuzzy entries: 'Sign in'" in result.stderr


def test_fuzzy_entry_fails_in_the_source_language_too(project: Path) -> None:
    write_po(project, "en", ENGLISH.replace('msgid "Sign in"', '#, fuzzy\nmsgid "Sign in"'))
    result = run_checker(project)
    assert result.returncode == 1
    assert "en/LC_MESSAGES/messages.po: fuzzy entries: 'Sign in'" in result.stderr


def test_fuzzy_header_fails(project: Path) -> None:
    path = project / "locales" / "pl" / "LC_MESSAGES" / "messages.po"
    path.write_text("#, fuzzy\n" + path.read_text(encoding="utf-8"), encoding="utf-8")
    result = run_checker(project)
    assert result.returncode == 1
    assert "header is marked fuzzy" in result.stderr


def test_new_source_string_makes_catalogs_out_of_date(project: Path) -> None:
    (project / "src" / "code.py").write_text("label = _('Run now')\n", encoding="utf-8")
    result = run_checker(project)
    assert result.returncode == 1
    assert "en/LC_MESSAGES/messages.po: missing messages (run `make i18n`): 'Run now'" in (
        result.stderr
    )
    assert "pl/LC_MESSAGES/messages.po: missing messages" in result.stderr


def test_removed_source_string_makes_catalogs_out_of_date(project: Path) -> None:
    (project / "src" / "page.html").write_text("<h1>{{ _('Sign in') }}</h1>\n", encoding="utf-8")
    result = run_checker(project)
    assert result.returncode == 1
    assert "messages no longer in the sources (run `make i18n`): '%(num)s run'" in result.stderr


def test_placeholder_mismatch_fails(project: Path) -> None:
    (project / "src" / "page.html").write_text(
        "{{ _('Sign in') }}{{ _('%(count)s left') }}\n", encoding="utf-8"
    )
    write_po(project, "en", 'msgid "Sign in"\nmsgstr ""\n\nmsgid "%(count)s left"\nmsgstr ""\n')
    write_po(
        project,
        "pl",
        'msgid "Sign in"\nmsgstr "Zaloguj"\n\nmsgid "%(count)s left"\nmsgstr "%(n)s"\n',
    )
    result = run_checker(project)
    assert result.returncode == 1
    assert "'%(count)s left'" in result.stderr


def test_source_language_catalog_is_required(project: Path) -> None:
    (project / "locales" / "en" / "LC_MESSAGES" / "messages.po").unlink()
    result = run_checker(project)
    assert result.returncode == 1
    assert "no catalog for the source language 'en'" in result.stderr


def test_unreadable_catalog_fails(project: Path) -> None:
    write_po(project, "pl", 'msgid "Sign in"\n\nmsgid "%(num)s run"\n')
    result = run_checker(project)
    assert result.returncode == 1
    assert "cannot be read" in result.stderr
