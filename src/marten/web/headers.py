"""Security headers added to every HTTP response of the app."""

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# No other page may show the panel in a frame, so it cannot be clickjacked (e.g. a hidden
# "Run now" button under a decoy). X-Frame-Options covers older browsers; frame-ancestors
# is the current standard.
FRAME_OPTIONS = "DENY"
FRAME_ANCESTORS_POLICY = "frame-ancestors 'none'"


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


class SecurityHeadersMiddleware:
    """Adds the framing headers to every HTTP response, error pages and static files included."""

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
                add_frame_headers(MutableHeaders(scope=message))
            await send(message)

        await self.app(scope, receive, send_with_headers)
