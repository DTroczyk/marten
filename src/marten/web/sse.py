"""Server-Sent Events encoding (https://html.spec.whatwg.org/multipage/server-sent-events.html)."""

import re

_LINE_BREAK = re.compile(r"\r\n|\r|\n")

KEEPALIVE_COMMENT = ": keepalive\n\n"
"""A comment line: ignored by the browser, keeps proxies and the connection check busy."""


def sse_event(event: str, data: str) -> str:
    """One event named ``event`` carrying ``data``.

    Every line of ``data`` gets its own ``data:`` field; the browser joins them with ``\\n``.
    CR, LF and CRLF all end a line in SSE, so each of them becomes a line break, and no
    text in ``data`` can end the event early or add fields. ``event`` must be a fixed name.
    """
    fields = "".join(f"data: {line}\n" for line in _LINE_BREAK.split(data))
    return f"event: {event}\n{fields}\n"
