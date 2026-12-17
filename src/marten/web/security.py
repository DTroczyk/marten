"""App-wide request guards: authentication (protected by default) and CSRF tokens.

Both run as app-level dependencies, so every route gets them without opting in. A route is
public only when its endpoint is marked with :func:`public`.
"""

import hmac
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from starlette.responses import RedirectResponse, Response

from marten.auth.authenticator import Authenticator
from marten.auth.sessions import SessionManager
from marten.web.urls import safe_redirect_path, url_path

CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")
_PUBLIC_ATTRIBUTE = "__marten_public__"
_SESSION_CSRF_ATTRIBUTE = "__marten_session_csrf__"
CSRF_ERROR_DETAIL = "CSRF token missing or invalid"

# Public forms (login, language) are posted by anonymous clients, and FastAPI parses form
# fields before any dependency runs: neither authentication nor the login rate limit can stop
# a large body. Their routes cap the body (413 on a larger Content-Length, or as soon as more
# has been read) and the form. The login form holds a CSRF token, a password and ``next``: at
# most 2048 characters, up to 12 bytes each when percent-encoded as UTF-8. 32 KiB fits that,
# a long password and multipart framing.
PUBLIC_FORM_MAX_BODY_BYTES = 32 * 1024
PUBLIC_FORM_MAX_FIELDS = 8


def public[EndpointT: Callable[..., Any]](endpoint: EndpointT) -> EndpointT:
    """Mark a route endpoint as reachable without authentication; put it below ``@router.get``."""
    setattr(endpoint, _PUBLIC_ATTRIBUTE, True)
    return endpoint


def is_public_route(route: object) -> bool:
    """Return whether ``route`` (a FastAPI route) has an endpoint marked with :func:`public`."""
    return getattr(getattr(route, "endpoint", None), _PUBLIC_ATTRIBUTE, False) is True


def accepts_session_token[EndpointT: Callable[..., Any]](endpoint: EndpointT) -> EndpointT:
    """Let a public endpoint also accept the CSRF token of the session; put it below ``@public``.

    For forms shown both on the login page and to signed-in users (the language switcher).
    """
    setattr(endpoint, _SESSION_CSRF_ATTRIBUTE, True)
    return endpoint


def _accepts_session_token(route: object) -> bool:
    return getattr(getattr(route, "endpoint", None), _SESSION_CSRF_ATTRIBUTE, False) is True


class AuthenticationRequired(Exception):
    """Raised when a protected route is requested without authentication."""


async def require_authentication(request: Request) -> None:
    """App dependency: reject unauthenticated requests to every route not marked public."""
    if is_public_route(request.scope.get("route")):
        return
    authenticator: Authenticator = request.app.state.authenticator
    identity = await authenticator.authenticate(request)
    if identity is None:
        raise AuthenticationRequired
    request.state.identity = identity


def handle_authentication_required(request: Request, exc: Exception) -> Response:
    """Answer an unauthenticated request.

    Page loads are redirected to the login page with the page as ``next``; htmx requests get
    401 with ``HX-Redirect`` so the browser leaves the page; anything else gets 401.
    """
    login = url_path(request, "login")
    if request.headers.get("hx-request") == "true":
        return Response(status_code=401, headers={"HX-Redirect": login})
    if request.method not in ("GET", "HEAD"):
        return Response(status_code=401)
    query = f"?{request.url.query}" if request.url.query else ""
    target = safe_redirect_path(f"{request.url.path}{query}", request.app.state.settings.base_path)
    location = f"{login}?{urlencode({'next': target})}" if target else login
    return RedirectResponse(location, status_code=303)


async def _submitted_csrf_token(request: Request) -> str | None:
    """The token from the ``X-CSRF-Token`` header, else from the ``csrf_token`` form field."""
    header = request.headers.get(CSRF_HEADER)
    if header is not None:
        return header
    content_type = request.headers.get("content-type", "")
    if not content_type.startswith(_FORM_TYPES):
        return None
    value = (await request.form()).get(CSRF_FORM_FIELD)
    return value if isinstance(value, str) else None


class InvalidCsrfToken(HTTPException):
    """A state-changing request without the expected CSRF token (403)."""

    def __init__(self) -> None:
        super().__init__(status_code=403, detail=CSRF_ERROR_DETAIL)


async def require_csrf_token(request: Request) -> None:
    """App dependency: state-changing requests must send the expected CSRF token (else 403).

    Protected routes expect the token of the signed-in session; public routes (the login
    form) the token of the login form cookie. Public routes marked with
    :func:`accepts_session_token` accept either.
    """
    if request.method not in UNSAFE_METHODS:
        return
    sessions: SessionManager = request.app.state.sessions
    route = request.scope.get("route")
    if not is_public_route(route):
        candidates = [sessions.load(request)]
    elif _accepts_session_token(route):
        candidates = [sessions.load_login_form(request), sessions.load(request)]
    else:
        candidates = [sessions.load_login_form(request)]
    submitted = await _submitted_csrf_token(request)
    if not submitted or not any(
        hmac.compare_digest(submitted.encode(), expected.csrf_token.encode())
        for expected in candidates
        if expected is not None
    ):
        raise InvalidCsrfToken
