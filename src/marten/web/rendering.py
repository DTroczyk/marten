"""Jinja2 templates and static files shipped inside the package."""

from pathlib import Path
from typing import Any

import jinja2
from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

from marten.auth.sessions import SessionData, SessionManager
from marten.web.urls import url_path

WEB_DIR = Path(__file__).parent
TEMPLATES_DIR = WEB_DIR / "templates"
STATIC_DIR = WEB_DIR / "static"


@jinja2.pass_context
def _url_path(context: jinja2.runtime.Context, name: str, /, **path_params: Any) -> str:
    return url_path(context["request"], name, **path_params)


def create_templates() -> Jinja2Templates:
    """Build the template renderer; templates get ``url_path()`` for every app URL."""
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(TEMPLATES_DIR),
        autoescape=True,
        undefined=jinja2.StrictUndefined,
    )
    env.globals["url_path"] = _url_path
    return Jinja2Templates(env=env)


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    *,
    status_code: int = 200,
    session: SessionData | None = None,
) -> Response:
    """Render template ``name`` with the CSRF token of ``session`` (default: the request's)."""
    if session is None:
        sessions: SessionManager = request.app.state.sessions
        session = sessions.load(request)
    templates: Jinja2Templates = request.app.state.templates
    full_context = {"csrf_token": session.csrf_token if session else "", **(context or {})}
    return templates.TemplateResponse(request, name, full_context, status_code=status_code)
