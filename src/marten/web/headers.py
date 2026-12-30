"""Security headers added to HTTP responses of the app."""

from starlette.datastructures import MutableHeaders
from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# No other page may show the panel in a frame, so it cannot be clickjacked (e.g. a hidden
# "Run now" button under a decoy). X-Frame-Options covers older browsers; frame-ancestors
# is the current standard.
FRAME_OPTIONS = "DENY"
FRAME_ANCESTORS_POLICY = "frame-ancestors 'none'"

# Pages for a signed-in user hold private data and the session's CSRF token: no browser or
# proxy cache may keep them, e.g. to show them again from history after signing out.
PRIVATE_PAGE_CACHE_CONTROL = "no-store"


def add_frame_headers(headers: MutableHeaders) -> None:
    """Forbid framing, keeping what the response already says about it.

    An ``X-Frame-Options`` the response sets is kept. A ``Content-Security-Policy`` is added
    unless one already has ``frame-ancestors``: browsers enforce every policy, so an extra one
    only tightens a response's own policy (e.g. ``sandbox``) and never replaces it.
    """
    if "x-frame-options" not in headers:
        headers["X-Frame-Options"] = FRAME_OPTIONS
    policies = headers.getlist("content-security-policy")
    if not any("frame-ancestors" in policy.lower() for policy in policies):
        headers.append("Content-Security-Policy", FRAME_ANCESTORS_POLICY)


def _is_signed_in(scope: Scope) -> bool:
    """Whether the request passed authentication (the templates' ``signed_in``)."""
    return hasattr(Request(scope).state, "identity")


def add_private_page_cache_control(headers: MutableHeaders, scope: Scope) -> None:
    """Send an HTML response to a signed-in user with ``Cache-Control: no-store``.

    A ``Cache-Control`` the response sets itself is kept.
    """
    if "cache-control" in headers:
        return
    is_html = headers.get("content-type", "").lower().startswith("text/html")
    if is_html and _is_signed_in(scope):
        headers["Cache-Control"] = PRIVATE_PAGE_CACHE_CONTROL


class SecurityHeadersMiddleware:
    """Adds security headers to every HTTP response, error pages and static files included.

    Every response gets the framing headers; an HTML response to a signed-in user also gets
    ``Cache-Control: no-store``.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the request, adding the headers when the response starts."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                add_frame_headers(headers)
                add_private_page_cache_control(headers, scope)
            await send(message)

        await self.app(scope, receive, send_with_headers)
