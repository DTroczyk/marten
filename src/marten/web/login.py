"""Login and logout for ``AUTH_MODE=password`` (spec §7)."""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from marten.auth.authenticator import OWNER, Authenticator
from marten.auth.passwords import verify_password
from marten.auth.ratelimit import record_failure, retry_after
from marten.auth.sessions import SessionManager, new_session
from marten.config import Settings
from marten.db.engine import get_session
from marten.db.types import utcnow
from marten.proxies import client_ip
from marten.web.rendering import render
from marten.web.security import public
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
    return render(
        request,
        "login.html",
        {"next_path": next_path, "error": error},
        status_code=status_code,
    )


def _after_login(request: Request, next_path: str | None) -> RedirectResponse:
    return RedirectResponse(next_path or url_path(request, "home"), status_code=303)


@router.get("/login", name="login")
@public
async def login_page(
    request: Request, next_param: Annotated[str | None, Query(alias="next")] = None
) -> Response:
    """Show the login form; give the browser an anonymous session carrying a CSRF token."""
    settings: Settings = request.app.state.settings
    _password_hash(settings)
    next_path = safe_redirect_path(next_param, settings.base_path)
    authenticator: Authenticator = request.app.state.authenticator
    if await authenticator.authenticate(request) is not None:
        return _after_login(request, next_path)
    sessions: SessionManager = request.app.state.sessions
    session = sessions.load(request)
    if session is not None:
        return _login_page(request, next_path, None, 200)
    session = new_session(subject=None)
    response = render(
        request, "login.html", {"next_path": next_path, "error": None}, session=session
    )
    sessions.save(request, response, session)
    return response


@router.post("/login", name="login_submit")
@public
async def login_submit(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
    password: Annotated[str, Form()] = "",
    next_param: Annotated[str | None, Form(alias="next")] = None,
) -> Response:
    """Check the password (rate-limited per client IP) and start a new signed-in session."""
    settings: Settings = request.app.state.settings
    password_hash = _password_hash(settings)
    next_path = safe_redirect_path(next_param, settings.base_path)
    address = client_ip(request, settings.trusted_proxies)
    now = utcnow()

    wait = await retry_after(db, address, now)
    if wait is not None:
        response = _login_page(request, next_path, "rate_limited", 429)
        response.headers["Retry-After"] = str(wait)
        return response

    if not await verify_password(password_hash.get_secret_value(), password):
        await record_failure(db, address, now)
        await db.commit()
        logger.warning("Failed login from %s", address)
        return _login_page(request, next_path, "wrong_password", 401)

    # A new session on login: the anonymous session's CSRF token is not reused.
    sessions: SessionManager = request.app.state.sessions
    response = _after_login(request, next_path)
    sessions.save(request, response, new_session(subject=OWNER))
    return response


@router.post("/logout", name="logout")
async def logout(request: Request) -> Response:
    """End the session and go back to the login page."""
    sessions: SessionManager = request.app.state.sessions
    response = RedirectResponse(url_path(request, "login"), status_code=303)
    sessions.clear(request, response)
    return response
