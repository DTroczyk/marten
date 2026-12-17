"""The language switcher (spec §10): remembers the chosen UI language in a cookie."""

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Form, Request
from starlette.responses import RedirectResponse, Response

from marten.auth.sessions import cookie_is_secure
from marten.config import Settings
from marten.web.i18n import LANGUAGE_COOKIE, I18n
from marten.web.security import (
    PUBLIC_FORM_MAX_BODY_BYTES,
    PUBLIC_FORM_MAX_FIELDS,
    accepts_session_token,
    public,
)
from marten.web.urls import safe_redirect_path, url_path

LANGUAGE_COOKIE_MAX_AGE = timedelta(days=365)

router = APIRouter()


@router.post(
    "/language",
    name="set_language",
    max_body_size=PUBLIC_FORM_MAX_BODY_BYTES,
    form_limits={"max_fields": PUBLIC_FORM_MAX_FIELDS, "max_files": 0},
)
@public
@accepts_session_token
async def set_language(
    request: Request,
    language: Annotated[str, Form()] = "",
    next_param: Annotated[str | None, Form(alias="next")] = None,
) -> Response:
    """Store ``language`` in the ``marten_lang`` cookie and go back to the page it came from.

    Public so that it works on the login page; the CSRF check still applies, with the token of
    the login form or of the session (the switcher is on every page). An unsupported
    language is ignored, and ``next`` is followed only when it is a same-origin app path.
    """
    settings: Settings = request.app.state.settings
    target = safe_redirect_path(next_param, settings.base_path) or url_path(request, "home")
    response = RedirectResponse(target, status_code=303)
    i18n: I18n = request.app.state.i18n
    if language in i18n.languages:
        response.set_cookie(
            LANGUAGE_COOKIE,
            language,
            max_age=int(LANGUAGE_COOKIE_MAX_AGE.total_seconds()),
            path=settings.base_path or "/",
            secure=cookie_is_secure(request, settings),
            httponly=True,
            samesite="lax",
        )
    return response
