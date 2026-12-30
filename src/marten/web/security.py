"""App-wide request guards: authentication (protected by default) and CSRF tokens.

Both run as app-level dependencies, so every route gets them without opting in. A route is
public only when its endpoint is marked with :func:`public`.
"""

import hmac
from collections.abc import Callable
from typing import Any
from urllib.parse import SplitResult, urlencode, urlsplit

from fastapi import HTTPException, Request
from starlette.responses import RedirectResponse, Response

from marten.auth.authenticator import Authenticator
from marten.auth.sessions import SessionManager
from marten.proxies import request_scheme
from marten.web.urls import is_page_path, safe_redirect_path, url_path

CSRF_FORM_FIELD = "csrf_token"
CSRF_HEADER = "X-CSRF-Token"
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_FORM_TYPES = ("application/x-www-form-urlencoded", "multipart/form-data")
_PUBLIC_ATTRIBUTE = "__marten_public__"
_SESSION_CSRF_ATTRIBUTE = "__marten_session_csrf__"
CSRF_ERROR_DETAIL = "CSRF token missing or invalid"
_DEFAULT_PORTS = {"http": 80, "https": 443}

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


def _origin(scheme: str, url: SplitResult) -> tuple[str, str, int | None] | None:
    """The origin of ``url`` as (scheme, host, port) with the port made explicit, or ``None``."""
    try:
        port = url.port
    except ValueError:
        return None
    if not url.hostname or url.username is not None or url.password is not None:
        return None
    return scheme, url.hostname.lower(), port if port is not None else _DEFAULT_PORTS.get(scheme)


def _same_origin_referer(request: Request) -> str | None:
    """The path and query of the ``Referer`` header if it has the request's own origin.

    The request's origin is its scheme (``X-Forwarded-Proto`` only from a trusted proxy), host
    and port as the app sees them; a Referer from any other origin is ignored. The result
    still has to pass :func:`safe_redirect_path`.
    """
    referer = request.headers.get("referer")
    if not referer:
        return None
    try:
        parts = urlsplit(referer)
        own = urlsplit(str(request.url))
    except ValueError:
        return None
    scheme = request_scheme(request, request.app.state.settings.trusted_proxies)
    origin = _origin(parts.scheme.lower(), parts)
    if origin is None or origin != _origin(scheme, own):
        return None
    query = f"?{parts.query}" if parts.query else ""
    return f"{parts.path}{query}"


def _is_form_post(request: Request) -> bool:
    """Whether the request looks like an HTML form submission (forms only POST)."""
    content_type = request.headers.get("content-type", "")
    return request.method == "POST" and content_type.startswith(_FORM_TYPES)


def is_browser_form_post(request: Request) -> bool:
    """Whether the request is an HTML form submitted by the browser itself (not by htmx)."""
    return request.headers.get("hx-request") != "true" and _is_form_post(request)


def referring_page(request: Request) -> str | None:
    """The page a form was posted from: a same-origin ``Referer`` that a GET can open.

    ``None`` when there is no such Referer, or when it is a form shown again at its POST URL.
    The result still has to pass :func:`safe_redirect_path`.
    """
    target = _same_origin_referer(request)
    if target is None or not is_page_path(request, target):
        return None
    return target


def _login_redirect(request: Request, target: str | None) -> Response:
    """A 303 to the login page, with ``target`` as ``next`` when it is a safe redirect path."""
    login = url_path(request, "login")
    safe_target = safe_redirect_path(target, request.app.state.settings.base_path)
    location = f"{login}?{urlencode({'next': safe_target})}" if safe_target else login
    return RedirectResponse(location, status_code=303)


def handle_authentication_required(request: Request, exc: Exception) -> Response:
    """Answer an unauthenticated request.

    htmx requests get 401 with ``HX-Redirect`` so the browser leaves the page. Page loads are
    redirected to the login page with the page as ``next``. Form posts (e.g. after the session
    expired) are redirected to the login page with the form's page as ``next``, taken from a
    same-origin ``Referer`` that a GET can open (not a form shown again at its POST URL);
    signing out needs no ``next``. Anything else gets 401.
    """
    if request.headers.get("hx-request") == "true":
        return Response(status_code=401, headers={"HX-Redirect": url_path(request, "login")})
    if request.method in ("GET", "HEAD"):
        query = f"?{request.url.query}" if request.url.query else ""
        return _login_redirect(request, f"{request.url.path}{query}")
    if _is_form_post(request):
        route_name = getattr(request.scope.get("route"), "name", None)
        target = None if route_name == "logout" else referring_page(request)
        return _login_redirect(request, target)
    return Response(status_code=401)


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
