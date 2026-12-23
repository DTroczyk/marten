"""Turning the app's own logged errors into ``AppError`` events."""

import logging
from datetime import UTC, datetime

from marten.events.dispatcher import EventDispatcher
from marten.events.model import app_error
from marten.logging_setup import SecretMaskingFilter
from marten.masking import SecretsInUse

EXCLUDED_LOGGER = "marten.events"
"""Records from this logger and its children are ignored, so sink failures cannot loop."""


class AppErrorHandler(logging.Handler):
    """Emits an ``AppError`` event for every ERROR or worse record that carries an exception.

    With ``secrets``, the record is masked with the secrets in use (those of active runs
    included) before it is converted; the dispatcher masks the app's secret settings anyway.
    """

    def __init__(self, dispatcher: EventDispatcher, secrets: SecretsInUse | None = None) -> None:
        super().__init__(level=logging.ERROR)
        self._dispatcher = dispatcher
        self._exception_formatter = logging.Formatter()
        if secrets is not None:
            self.addFilter(SecretMaskingFilter(secrets))

    def emit(self, record: logging.LogRecord) -> None:
        """Convert ``record`` when it has exception info and does not come from ``events``."""
        if record.name == EXCLUDED_LOGGER or record.name.startswith(f"{EXCLUDED_LOGGER}."):
            return
        if not record.exc_info or record.exc_info[0] is None:
            return
        try:
            # The masking filter leaves the masked traceback in exc_text.
            exception = record.exc_text or self._exception_formatter.formatException(
                record.exc_info
            )
            timestamp = datetime.fromtimestamp(record.created, UTC)
            self._dispatcher.emit(app_error(record.getMessage(), exception, timestamp=timestamp))
        except Exception:  # logging handlers must not raise
            self.handleError(record)
