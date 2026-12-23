"""Standard library logging for the app's own messages (not script output)."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from marten.masking import SecretsInUse

LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

QUIET_LOGGERS = ("asyncssh", "httpx", "httpcore")
"""Libraries logged at WARNING only: asyncssh logs every remote command, including the
parameter values of host runs, and its connection details at INFO. httpx logs every Seq
request at INFO (about one line per second while scripts produce output), and the line
would include the userinfo of ``SEQ_URL``; httpcore logs the same requests in more detail."""


def configure_logging() -> None:
    """Send app and server logs to stderr at INFO level in one format."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class SecretMaskingFilter(logging.Filter):
    """Masks the secrets in use in a record's message, exception text and stack.

    The record is changed in place, so every handler after this one sees the masked text.
    """

    def __init__(self, secrets: SecretsInUse) -> None:
        super().__init__()
        self._secrets = secrets
        self._formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask ``record``; it is always handled."""
        masker = self._secrets.masker()
        if not masker:
            return True
        try:
            message = record.getMessage()
        except Exception:  # a broken record is left to the handler, which reports it
            return True
        record.msg, record.args = masker.mask(message), None
        if record.exc_info and not record.exc_text:
            # Formatters reuse exc_text, so the traceback is only ever written masked.
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = masker.mask(record.exc_text)
        if record.stack_info:
            record.stack_info = masker.mask(record.stack_info)
        return True


@contextmanager
def masked_app_log(secrets: SecretsInUse) -> Iterator[None]:
    """Mask ``secrets`` in everything the root logger's handlers write until exit.

    The app's and the server's loggers propagate to the root logger, where
    :func:`configure_logging` puts the stderr handler.
    """
    log_filter = SecretMaskingFilter(secrets)
    handlers = list(logging.getLogger().handlers)
    for handler in handlers:
        handler.addFilter(log_filter)
    try:
        yield
    finally:
        for handler in handlers:
            handler.removeFilter(log_filter)
