"""Login and logout for ``AUTH_MODE=password`` (spec §7)."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import JSONResponse, RedirectResponse, Response

from marten.auth.authenticator import OWNER, Authenticator
from marten.auth.passwords import verify_password
from marten.auth.ratelimit import (
    LOGIN_BUSY_RETRY_AFTER,
    LoginGate,
    LoginQueueFull,
    rate_limit_key,
    record_failure,
    retry_after,
)
from marten.auth.sessions import SessionManager, new_session
from marten.config import Settings
from marten.db.engine import get_session
from marten.db.types import utcnow
from marten.events.dispatcher import EventDispatcher
from marten.events.model import login_failed
from marten.proxies import client_ip
from marten.web.headers import PRIVATE_PAGE_CACHE_CONTROL
from marten.web.rendering import render
from marten.web.security import (
    CSRF_ERROR_DETAIL,
    PUBLIC_FORM_MAX_BODY_BYTES,
    PUBLIC_FORM_MAX_FIELDS,
    is_browser_form_post,
    public,
    referring_page,
)
from marten.web.urls import safe_redirect_path, url_path

logger = logging.getLogger(__name__)

router = APIRouter()


def _password_hash(settings: Settings) -> SecretStr:
    """The configured hash; the login form does not exist in other auth modes."""
    if settings.app_password_hash is None:
        raise HTTPException(status_code=404)
    return settings.app_password_hash


def _login_page(
    request: Request, next_path: str | None, error: str | None, status_code: int
) -> Response:
    """Render the login form with the token of the login form cookie, set when missing.

    The session cookie is left alone, so a signed-in user whose cookie was not sent (a link
    from another site with ``SameSite=Strict``) is not signed out by seeing this page.
    """
    sessions: SessionManager = request.app.state.sessions
    form = sessions.load_login_form(request)
    fresh = form is None
    form = form or new_session(subject=None)
    response = render(
        request,
        "login.html",
        {"next_path": next_path, "error": error},
        status_code=status_code,
        session=form,
    )
    if fresh:
        sessions.save_login_form(request, response, form)
    return response


def _too_many(request: Request, next_path: str | None, error: str, wait: int) -> Response:
    """The login form with a 429 answer that asks the client to wait ``wait`` seconds."""
    response = _login_page(request, next_path, error, 429)
    response.headers["Retry-After"] = str(wait)
    return response


def _after_login(request: Request, next_path: str | None) -> RedirectResponse:
    return RedirectResponse(next_path or url_path(request, "home"), status_code=303)


@router.get("/login", name="login")
@public
async def login_page(
    request: Request, next_param: Annotated[str | None, Query(alias="next")] = None
) -> Response:
    """Show the login form; its CSRF token lives in the login form cookie."""
    settings: Settings = request.app.state.settings
    _password_hash(settings)
    next_path = safe_redirect_path(next_param, settings.base_path)
    authenticator: Authenticator = request.app.state.authenticator
    if await authenticator.authenticate(request) is not None:
        return _after_login(request, next_path)
    return _login_page(request, next_path, None, 200)


@router.post(
    "/login",
    name="login_submit",
    max_body_size=PUBLIC_FORM_MAX_BODY_BYTES,
    form_limits={"max_fields": PUBLIC_FORM_MAX_FIELDS, "max_files": 0},
)
@public
async def login_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
    password: Annotated[str, Form()] = "",
    next_param: Annotated[str | None, Form(alias="next")] = None,
) -> Response:
    """Check the password (rate-limited per client) and start a new signed-in session.

    Attempts are handled one at a time through the app's :class:`LoginGate`: the rate limit
    check, the verification and the record of a failure cannot interleave, and only one
    argon2 verification (64 MiB) runs. When too many attempts already wait, or this client
    already has one waiting or in progress, the answer is 429.
    """
    settings: Settings = request.app.state.settings
    password_hash = _password_hash(settings)
    next_path = safe_redirect_path(next_param, settings.base_path)
    address = client_ip(request, settings.trusted_proxies)
    key = rate_limit_key(address)
    login_gate: LoginGate = request.app.state.login_gate

    # A rate-limited client is answered before it queues, so it cannot hold a place.
    wait = await retry_after(db, key, utcnow())
    await db.rollback()  # end the read; the check inside the turn sees newer failures
    if wait is not None:
        return _too_many(request, next_path, "rate_limited", wait)

    try:
        async with login_gate.turn(key):
            now = utcnow()
            wait = await retry_after(db, key, now)
            if wait is not None:
                return _too_many(request, next_path, "rate_limited", wait)

            if not await verify_password(password_hash.get_secret_value(), password):
                await record_failure(db, key, now)
                await db.commit()
                logger.warning("Failed login from %s", address)
                events: EventDispatcher = request.app.state.events
                events.emit(login_failed(address))
                return _login_page(request, next_path, "wrong_password", 401)
    except LoginQueueFull:
        return _too_many(request, next_path, "busy", LOGIN_BUSY_RETRY_AFTER)

    # A new session with its own CSRF token; the login form token is discarded.
    sessions: SessionManager = request.app.state.sessions
    response = _after_login(request, next_path)
    sessions.save(request, response, new_session(subject=OWNER))
    sessions.clear_login_form(request, response)
    return response


async def handle_invalid_csrf_token(request: Request, exc: Exception) -> Response:
    """Answer a request without a valid CSRF token (403); its action has not been performed.

    An expired login form is shown again with a new token. Other forms posted by the browser
    (e.g. with the token of a session replaced by signing in again in another tab) get a
    translated page linking back to the page they came from, whose fresh token works. htmx
    and other requests get the plain JSON answer.
    """
    settings: Settings = request.app.state.settings
    if getattr(request.scope.get("route"), "name", None) == "login_submit":
        next_value = (await request.form()).get("next")
        next_path = safe_redirect_path(
            next_value if isinstance(next_value, str) else None, settings.base_path
        )
        return _login_page(request, next_path, "form_expired", 403)
    if not is_browser_form_post(request):
        return JSONResponse({"detail": CSRF_ERROR_DETAIL}, status_code=403)
    sessions: SessionManager = request.app.state.sessions
    back_path = safe_redirect_path(referring_page(request), settings.base_path)
    response = render(
        request,
        "form_expired.html",
        {"back_path": back_path},
        status_code=403,
        session=sessions.load(request) or sessions.load_login_form(request),
    )
    # It holds the current session's token even on a public route (the language switch),
    # where the security headers middleware does not see a signed-in request.
    response.headers["Cache-Control"] = PRIVATE_PAGE_CACHE_CONTROL
    return response


@router.post("/logout", name="logout")
async def logout(request: Request) -> Response:
    """End the session and go back to the login page."""
    sessions: SessionManager = request.app.state.sessions
    response = RedirectResponse(url_path(request, "login"), status_code=303)
    sessions.clear(request, response)
    return response
