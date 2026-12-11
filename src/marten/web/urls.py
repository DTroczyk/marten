"""App URLs: paths of named routes under ``BASE_PATH`` and validation of redirect targets."""

from typing import Any
from urllib.parse import unquote, urlsplit

from starlette.requests import HTTPConnection

MAX_REDIRECT_LENGTH = 2048


def url_path(connection: HTTPConnection, name: str, /, **path_params: Any) -> str:
    """Return the path of the route ``name``, including ``BASE_PATH``.

    Paths are relative to the host on purpose: they stay correct behind a reverse proxy
    whatever host name and scheme the browser used.
    """
    return str(connection.app.url_path_for(name, **path_params))


def safe_redirect_path(value: str | None, base_path: str) -> str | None:
    """Return ``value`` if it is a same-origin path under ``base_path``, else ``None``.

    Accepted: an absolute path such as ``/marten/runs?page=2``. Rejected: anything with a
    scheme or host (``https://x``, ``//x``), backslashes, control characters, ``.``/``..``
    segments (also percent-encoded), or a path outside ``base_path``.
    """
    if not value or len(value) > MAX_REDIRECT_LENGTH:
        return None
    if "\\" in value or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value):
        return None
    if not value.startswith("/") or value.startswith("//"):
        return None
    # Starting with a single slash, the value cannot carry a scheme or host.
    parts = urlsplit(value)
    segments = {unquote(segment) for segment in parts.path.split("/")}
    if "." in segments or ".." in segments:
        return None
    if base_path and parts.path != base_path and not parts.path.startswith(f"{base_path}/"):
        return None
    return value
