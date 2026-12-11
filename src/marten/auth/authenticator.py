"""Who is making a request: one :class:`Authenticator` implementation per ``AUTH_MODE``.

Routes never look at cookies or headers themselves; the web layer asks the app's
authenticator, so another mode (reverse proxy authentication, M2) plugs in here.
"""

from dataclasses import dataclass
from typing import Protocol

from starlette.requests import HTTPConnection

from marten.auth.sessions import SessionManager
from marten.config import ConfigurationError, Settings

OWNER = "owner"
"""Subject of the single account in password mode."""


@dataclass(frozen=True)
class Identity:
    """The authenticated user of a request."""

    subject: str


class Authenticator(Protocol):
    """Decides whether a request is authenticated."""

    async def authenticate(self, connection: HTTPConnection) -> Identity | None:
        """Return the identity behind the request, or ``None`` when it is not authenticated."""
        ...


class PasswordAuthenticator:
    """``AUTH_MODE=password``: the request carries a valid session of a signed-in user."""

    def __init__(self, sessions: SessionManager) -> None:
        self._sessions = sessions

    async def authenticate(self, connection: HTTPConnection) -> Identity | None:
        """Return the identity stored in the session cookie, if any."""
        session = self._sessions.load(connection)
        if session is None or session.subject is None:
            return None
        return Identity(subject=session.subject)


def create_authenticator(settings: Settings, sessions: SessionManager) -> Authenticator:
    """Return the authenticator for ``AUTH_MODE``.

    Raises :class:`ConfigurationError` for a mode that is not implemented yet.
    """
    if settings.auth_mode == "password":
        return PasswordAuthenticator(sessions)
    raise ConfigurationError([f"AUTH_MODE: {settings.auth_mode} is not implemented yet"])
