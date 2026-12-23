"""Tests for run log lines as the run page shows them."""

import json
from zoneinfo import ZoneInfo

import pytest
from markupsafe import Markup

from marten.web.i18n import LOCALES_DIR, I18n, Localization, load_catalogs
from marten.web.run_log import log_html, log_lines_json

LINES = [
    "2026-01-05T23:30:15.123Z out | <script>alert(\"x\")</script> & 'quotes'",
    "2026-01-05T23:30:16.000Z err | oops <b>",
    "[log truncated: earlier output removed]",
]


@pytest.fixture(scope="module")
def i18n() -> I18n:
    return I18n(load_catalogs(LOCALES_DIR), "en", ZoneInfo("Europe/Warsaw"))


@pytest.fixture
def en(i18n: I18n) -> Localization:
    return i18n.localization("en")


def test_log_html_has_local_times_and_escaped_text(en: Localization) -> None:
    html = log_html(LINES, en)
    assert isinstance(html, Markup)
    assert html.split("\n") == [
        '<div class="log-line"><time class="log-time" datetime="2026-01-05T23:30:15.123000+00:00">'
        '00:30:15</time> <span class="log-text">'
        "&lt;script&gt;alert(&#34;x&#34;)&lt;/script&gt; &amp; &#39;quotes&#39;</span></div>",
        '<div class="log-line log-stderr"><time class="log-time" '
        'datetime="2026-01-05T23:30:16+00:00">00:30:16</time> <span class="log-text">'
        '<span class="visually-hidden">Error output: </span>oops &lt;b&gt;</span></div>',
        '<div class="log-line"><span class="log-time"></span> <span class="log-text">'
        "[log truncated: earlier output removed]</span></div>",
    ]
    assert "<script>" not in html


def test_log_html_labels_error_output_in_the_language(i18n: I18n) -> None:
    assert "Wyjście błędów: </span>oops" in log_html(LINES, i18n.localization("pl"))


def test_live_lines_are_json_lists(en: Localization) -> None:
    lines = json.loads(log_lines_json(LINES[:2], en))
    assert lines[0][0] == "00:30:15"
    assert lines[0][2:] == [False, "<script>alert(\"x\")</script> & 'quotes'"]
    assert lines[1][2:] == [True, "oops <b>"]
