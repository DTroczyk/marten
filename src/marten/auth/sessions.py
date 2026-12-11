"""Signed session cookies (spec §7).

The whole session lives in one cookie signed with ``APP_SECRET_KEY`` and a timestamp, so
there is no server-side session store. A cookie older than ``SESSION_MAX_AGE`` is rejected
by the signature check even if the browser still sends it. Logging out removes the cookie
from the browser; a copy of the cookie taken earlier stays valid until it expires.
"""

import secrets
import time

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.requests import HTTPConnection
from starlette.responses import Response

from marten.config import Settings
from marten.proxies import request_scheme

SESSION_COOKIE = "marten_session"
SESSION_SALT = "marten.session"
CSRF_TOKEN_BYTES = 32


class SessionData(BaseModel):
    """Content of a session: who is signed in (``None`` for anonymous) and its CSRF token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: str | None
    csrf_token: str
    issued_at: int


def new_session(subject: str | None) -> SessionData:
    """Create a session with a fresh CSRF token, for ``subject`` or anonymous."""
    return SessionData(
        subject=subject,
        csrf_token=secrets.token_urlsafe(CSRF_TOKEN_BYTES),
        issued_at=int(time.time()),
    )


class SessionManager:
    """Reads, writes and clears the session cookie for one app's settings."""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._serializer = URLSafeTimedSerializer(
            settings.app_secret_key.get_secret_value(), salt=SESSION_SALT
        )
        self._max_age = int(settings.session_max_age.total_seconds())
        self._path = settings.base_path or "/"

    def load(self, connection: HTTPConnection) -> SessionData | None:
        """Return the valid session of a request, or ``None``; cached on the request state."""
        if hasattr(connection.state, "session"):
            cached: SessionData | None = connection.state.session
            return cached
        session = self.decode(connection.cookies.get(SESSION_COOKIE))
        connection.state.session = session
        return session

    def decode(self, cookie: str | None) -> SessionData | None:
        """Return the session in a cookie value if its signature is valid and not expired."""
        if not cookie:
            return None
        try:
            payload = self._serializer.loads(cookie, max_age=self._max_age)
            return SessionData.model_validate(payload)
        except (BadData, ValidationError):
            return None

    def encode(self, session: SessionData) -> str:
        """Return the signed cookie value for ``session``."""
        return self._serializer.dumps(session.model_dump())

    def save(self, connection: HTTPConnection, response: Response, session: SessionData) -> None:
        """Set the session cookie on ``response`` and make it the request's current session."""
        response.set_cookie(
            SESSION_COOKIE,
            self.encode(session),
            max_age=self._max_age,
            path=self._path,
            secure=self._secure(connection),
            httponly=True,
            samesite="strict",
        )
        connection.state.session = session

    def clear(self, connection: HTTPConnection, response: Response) -> None:
        """Remove the session cookie in the browser."""
        response.delete_cookie(
            SESSION_COOKIE,
            path=self._path,
            secure=self._secure(connection),
            httponly=True,
            samesite="strict",
        )
        connection.state.session = None

    def _secure(self, connection: HTTPConnection) -> bool:
        """Whether the cookie gets ``Secure``, following ``SESSION_COOKIE_SECURE``."""
        mode = self._settings.session_cookie_secure
        if mode == "auto":
            return request_scheme(connection, self._settings.trusted_proxies) == "https"
        return mode == "true"
