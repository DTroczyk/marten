"""Turning the app's own logged errors into ``AppError`` events."""

import logging
from datetime import UTC, datetime

from marten.events.dispatcher import EventDispatcher
from marten.events.model import app_error

EXCLUDED_LOGGER = "marten.events"
"""Records from this logger and its children are ignored, so sink failures cannot loop."""


class AppErrorHandler(logging.Handler):
    """Emits an ``AppError`` event for every ERROR or worse record that carries an exception."""

    def __init__(self, dispatcher: EventDispatcher) -> None:
        super().__init__(level=logging.ERROR)
        self._dispatcher = dispatcher
        self._exception_formatter = logging.Formatter()

    def emit(self, record: logging.LogRecord) -> None:
        """Convert ``record`` when it has exception info and does not come from ``events``."""
        if record.name == EXCLUDED_LOGGER or record.name.startswith(f"{EXCLUDED_LOGGER}."):
            return
        if not record.exc_info or record.exc_info[0] is None:
            return
        try:
            exception = self._exception_formatter.formatException(record.exc_info)
            timestamp = datetime.fromtimestamp(record.created, UTC)
            self._dispatcher.emit(app_error(record.getMessage(), exception, timestamp=timestamp))
        except Exception:  # logging handlers must not raise
            self.handleError(record)
