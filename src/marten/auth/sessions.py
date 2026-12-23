"""Signed session cookies (spec §7).

The whole session lives in one cookie signed with ``APP_SECRET_KEY`` and a timestamp, so
there is no server-side session store. A cookie older than ``SESSION_MAX_AGE`` is rejected
by the signature check even if the browser still sends it. Logging out removes the cookie
from the browser; a copy of the cookie taken earlier stays valid until it expires, until the
password changes or until ``APP_SECRET_KEY`` is rotated (see :func:`session_salt`).
"""

import hashlib
import secrets
import time
from dataclasses import dataclass
from datetime import timedelta

from itsdangerous import BadData, URLSafeTimedSerializer
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from starlette.requests import HTTPConnection
from starlette.responses import Response

from marten.config import Settings
from marten.proxies import request_scheme

SESSION_COOKIE = "marten_session"
SESSION_SALT = "marten.session"
LOGIN_FORM_COOKIE = "marten_login"
LOGIN_FORM_SALT = "marten.login-form"
LOGIN_FORM_MAX_AGE = timedelta(hours=1)
"""Lifetime of the login form cookie; a form left open longer is shown again with a new token."""
CSRF_TOKEN_BYTES = 32


class SessionData(BaseModel):
    """Content of a session: who is signed in (``None`` for anonymous) and its CSRF token."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    subject: str | None
    csrf_token: str
    issued_at: int


def cookie_is_secure(connection: HTTPConnection, settings: Settings) -> bool:
    """Whether cookies set for this request get ``Secure``, following ``SESSION_COOKIE_SECURE``.

    ``auto`` follows the scheme the browser used, as seen through trusted proxies.
    """
    if settings.session_cookie_secure == "auto":
        return request_scheme(connection, settings.trusted_proxies) == "https"
    return settings.session_cookie_secure == "true"


def session_salt(password_hash: SecretStr | None) -> str:
    """Return the signing salt of the session cookie, bound to the configured password hash.

    A new ``APP_PASSWORD_HASH`` changes the salt, so every session signed before is rejected.
    The salt holds a SHA-256 digest of the hash, never the hash itself, and stays on the
    server. Without a password hash (``AUTH_MODE=proxy``) it is :data:`SESSION_SALT` with a
    ``.proxy`` suffix, so no session cookie carries over between the two modes or from releases
    that signed with the plain :data:`SESSION_SALT`.
    """
    if password_hash is None:
        return f"{SESSION_SALT}.proxy"
    digest = hashlib.sha256(password_hash.get_secret_value().encode()).hexdigest()
    return f"{SESSION_SALT}.{digest}"


def new_session(subject: str | None) -> SessionData:
    """Create a session with a fresh CSRF token, for ``subject`` or anonymous."""
    return SessionData(
        subject=subject,
        csrf_token=secrets.token_urlsafe(CSRF_TOKEN_BYTES),
        issued_at=int(time.time()),
    )


@dataclass(frozen=True)
class _CookieSpec:
    """One signed cookie: its name, signing salt, lifetime and request-state attribute."""

    name: str
    salt: str
    max_age: int
    state_attribute: str


class SessionManager:
    """Reads, writes and clears the signed cookies of one app's settings.

    Two cookies with the same attributes: the session of a signed-in user, and a short-lived
    login form cookie carrying the CSRF token of the login form. The login page never touches
    the session cookie, so opening it cannot sign out a user whose cookie was not sent (as
    with ``SameSite=Strict`` on a link from another site).

    Only the session cookie is bound to the password hash: the login form cookie carries no
    identity, just the CSRF token of the login form, and expires within an hour.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._secret = settings.app_secret_key.get_secret_value()
        self._path = settings.base_path or "/"
        self._session = _CookieSpec(
            SESSION_COOKIE,
            session_salt(settings.app_password_hash),
            int(settings.session_max_age.total_seconds()),
            "session",
        )
        self._login_form = _CookieSpec(
            LOGIN_FORM_COOKIE,
            LOGIN_FORM_SALT,
            int(LOGIN_FORM_MAX_AGE.total_seconds()),
            "login_form",
        )

    def load(self, connection: HTTPConnection) -> SessionData | None:
        """Return the valid session of a request, or ``None``; cached on the request state."""
        return self._load(self._session, connection)

    def decode(self, cookie: str | None) -> SessionData | None:
        """Return the session in a cookie value if its signature is valid and not expired."""
        return self._decode(self._session, cookie)

    def encode(self, session: SessionData) -> str:
        """Return the signed cookie value for ``session``."""
        return self._serializer(self._session).dumps(session.model_dump())

    def save(self, connection: HTTPConnection, response: Response, session: SessionData) -> None:
        """Set the session cookie on ``response`` and make it the request's current session."""
        self._save(self._session, connection, response, session)

    def clear(self, connection: HTTPConnection, response: Response) -> None:
        """Remove the session cookie in the browser."""
        self._clear(self._session, connection, response)

    def load_login_form(self, connection: HTTPConnection) -> SessionData | None:
        """Return the valid login form cookie of a request, or ``None``."""
        return self._load(self._login_form, connection)

    def save_login_form(
        self, connection: HTTPConnection, response: Response, form: SessionData
    ) -> None:
        """Set the login form cookie on ``response``."""
        self._save(self._login_form, connection, response, form)

    def clear_login_form(self, connection: HTTPConnection, response: Response) -> None:
        """Remove the login form cookie in the browser."""
        self._clear(self._login_form, connection, response)

    def _serializer(self, spec: _CookieSpec) -> URLSafeTimedSerializer:
        return URLSafeTimedSerializer(self._secret, salt=spec.salt)

    def _load(self, spec: _CookieSpec, connection: HTTPConnection) -> SessionData | None:
        if hasattr(connection.state, spec.state_attribute):
            cached: SessionData | None = getattr(connection.state, spec.state_attribute)
            return cached
        data = self._decode(spec, connection.cookies.get(spec.name))
        setattr(connection.state, spec.state_attribute, data)
        return data

    def _decode(self, spec: _CookieSpec, cookie: str | None) -> SessionData | None:
        if not cookie:
            return None
        try:
            payload = self._serializer(spec).loads(cookie, max_age=spec.max_age)
            return SessionData.model_validate(payload)
        except (BadData, ValidationError):
            return None

    def _save(
        self,
        spec: _CookieSpec,
        connection: HTTPConnection,
        response: Response,
        data: SessionData,
    ) -> None:
        response.set_cookie(
            spec.name,
            self._serializer(spec).dumps(data.model_dump()),
            max_age=spec.max_age,
            path=self._path,
            secure=cookie_is_secure(connection, self._settings),
            httponly=True,
            samesite="strict",
        )
        setattr(connection.state, spec.state_attribute, data)

    def _clear(self, spec: _CookieSpec, connection: HTTPConnection, response: Response) -> None:
        response.delete_cookie(
            spec.name,
            path=self._path,
            secure=cookie_is_secure(connection, self._settings),
            httponly=True,
            samesite="strict",
        )
        setattr(connection.state, spec.state_attribute, None)
