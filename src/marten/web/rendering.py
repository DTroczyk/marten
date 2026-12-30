"""Jinja2 templates and static files shipped inside the package."""

from pathlib import Path
from typing import Any

import jinja2
from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

from marten import __version__
from marten.auth.sessions import SessionData, SessionManager
from marten.web.cron_text import install_cron_text
from marten.web.formatting import install_formatting
from marten.web.i18n import I18n, install_translations
from marten.web.urls import MAX_REDIRECT_LENGTH, url_path

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


@jinja2.pass_context
def _url_path(context: jinja2.runtime.Context, name: str, /, **path_params: Any) -> str:
    return url_path(context["request"], name, **path_params)


def create_templates() -> Jinja2Templates:
    """Build the template renderer.

    Templates get ``url_path()`` for every app URL, ``marten_version`` (the running
    version), gettext for UI text and filters that format dates, times, durations and
    numbers and describe cron expressions in the request's language.
    """
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    env.globals["url_path"] = _url_path
    env.globals["marten_version"] = __version__
    install_translations(env)
    install_formatting(env)
    install_cron_text(env)
    return Jinja2Templates(env=env)


def _current_path(request: Request) -> str:
    """The path and query of the request, where the language switcher returns to.

    Empty when longer than a redirect target may be: the switcher would not follow it, and
    the form must stay within the body cap of public forms.
    """
    query = f"?{request.url.query}" if request.url.query else ""
    path = f"{request.url.path}{query}"
    return path if len(path) <= MAX_REDIRECT_LENGTH else ""


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    session: SessionData | None = None,
) -> Response:
    """Render template ``name`` in the request's language.

    The page gets the CSRF token of ``session`` (default: the request's), the active
    localization, what the language switcher needs and whether to show the navigation
    (``signed_in``: the request passed authentication).
    """
    if session is None:
        sessions: SessionManager = request.app.state.sessions
        session = sessions.load(request)
    i18n: I18n = request.app.state.i18n
    templates: Jinja2Templates = request.app.state.templates
    full_context = {
        "csrf_token": session.csrf_token if session else "",
        "signed_in": hasattr(request.state, "identity"),
        "localization": i18n.for_request(request),
        "language_options": i18n.options,
        "current_path": _current_path(request),
        **(context or {}),
    }
    return templates.TemplateResponse(request, name, full_context, status_code=status_code)
