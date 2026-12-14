"""Turning unhandled exceptions in requests into a logged error and a plain 500 response."""

import logging

from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)


class UnhandledErrorMiddleware:
    """Logs unhandled exceptions with their traceback through the ``marten`` logger.

    The log record becomes an ``AppError`` event; the client gets a plain 500 without details,
    or, if the response has already started, the exception is re-raised to abort it.
    Only the method and path are logged, never the query string, which may hold secrets.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Run the request and handle any exception it raises."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            logger.exception("Unhandled error in %s %s", scope["method"], scope["path"])
            if response_started:
                # Too late for a 500; the server has to abort the connection.
                raise
            response = PlainTextResponse("Internal Server Error", status_code=500)
            await response(scope, receive, send)
