"""Run log lines as the run page shows them: local time of day, stream and text.

The log file keeps UTC timestamps and ``out``/``err`` markers (:mod:`marten.logs.writer`);
the page shows the time in the configured time zone in its own column, drops the marker
and highlights standard error instead. The finished log is rendered by :func:`log_html` in a
worker thread; the live view gets the same lines as JSON in its Server-Sent Events
(``static/js/run-log.js``).
"""

import json
from collections.abc import Iterable
from dataclasses import dataclass

from markupsafe import Markup

from marten.logs.writer import parse_line
from marten.web.formatting import format_clock
from marten.web.i18n import Localization


@dataclass(frozen=True)
class ShownLogLine:
    """A log line on the run page; ``time`` and ``at`` (ISO 8601) are empty without a time."""

    time: str
    at: str
    stderr: bool
    text: str


def shown_log_lines(lines: Iterable[str], localization: Localization) -> list[ShownLogLine]:
    """The lines of a log file (without line breaks) as the run page shows them."""
    shown = []
    for line in lines:
        parsed = parse_line(line)
        if parsed.timestamp is None:
            shown.append(ShownLogLine("", "", parsed.stderr, parsed.text))
            continue
        time = format_clock(parsed.timestamp, localization.locale, localization.timezone)
        at = parsed.timestamp.isoformat()
        shown.append(ShownLogLine(time, at, parsed.stderr, parsed.text))
    return shown


def log_lines_json(lines: Iterable[str], localization: Localization) -> str:
    """The lines as the data of a live ``log`` event: ``[[time, at, stderr, text], ...]``."""
    shown = shown_log_lines(lines, localization)
    return json.dumps([[line.time, line.at, line.stderr, line.text] for line in shown])


_TIME = Markup('<time class="log-time" datetime="{at}">{time}</time>')
_NO_TIME = Markup('<span class="log-time"></span>')
_LABEL = Markup('<span class="visually-hidden">{label} </span>')
_ROW = Markup('<div class="{row_class}">{time} <span class="log-text">{label}{text}</span></div>')


def _line_html(line: ShownLogLine, stderr_label: str) -> Markup:
    """One row of the finished log; ``Markup.format`` escapes every value."""
    time = _TIME.format(at=line.at, time=line.time) if line.time else _NO_TIME
    label = _LABEL.format(label=stderr_label) if line.stderr else Markup()
    row_class = "log-line log-stderr" if line.stderr else "log-line"
    return _ROW.format(row_class=row_class, time=time, label=label, text=line.text)


def log_html(lines: Iterable[str], localization: Localization) -> Markup:
    """The rows of a finished log as HTML for the run page, like ``run-log.js`` builds them.

    A log can have ~100k lines, so the rows are built here, in a worker thread, rather than
    by a template loop on the event loop. Script output is escaped like any template value.
    """
    stderr_label = localization.gettext("Error output:")
    rows = (_line_html(line, stderr_label) for line in shown_log_lines(lines, localization))
    return Markup("\n").join(rows)
