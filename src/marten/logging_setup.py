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

UNFORMATTABLE_SUFFIX = "(arguments withheld: the message could not be formatted)"
"""Replaces the arguments of a message that cannot be formatted while secrets are in use."""

UNMASKABLE_MESSAGE = "(log record withheld: it could not be masked)"
"""Replaces the text of a record that the masking filter failed on."""


def configure_logging() -> None:
    """Send app and server logs to stderr at INFO level in one format."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


class SecretMaskingFilter(logging.Filter):
    """Masks the secrets in use in a record's message, exception text and stack.

    The record is changed in place, so every handler after this one sees the masked text.
    A message that cannot be formatted keeps only its masked template, since the handler
    would otherwise print its arguments unmasked; if masking fails, the record's text is
    replaced by :data:`UNMASKABLE_MESSAGE`. The filter never raises into the logging call.
    """

    def __init__(self, secrets: SecretsInUse) -> None:
        super().__init__()
        self._secrets = secrets
        self._formatter = logging.Formatter()

    def filter(self, record: logging.LogRecord) -> bool:
        """Mask ``record``; it is always handled."""
        try:
            self._mask(record)
        except Exception:  # logging filters are not guarded by the handler
            record.msg, record.args = UNMASKABLE_MESSAGE, None
            record.exc_text = UNMASKABLE_MESSAGE if record.exc_info else None
            record.stack_info = None
        return True

    def _mask(self, record: logging.LogRecord) -> None:
        masker = self._secrets.masker()
        if not masker:
            return
        try:
            message = record.getMessage()
        except Exception:  # the handler would print the raw arguments; keep the template
            message = f"{record.msg} {UNFORMATTABLE_SUFFIX}"
        record.msg, record.args = masker.mask(message), None
        if record.exc_info and not record.exc_text:
            # Formatters reuse exc_text, so the traceback is only ever written masked.
            record.exc_text = self._formatter.formatException(record.exc_info)
        if record.exc_text:
            record.exc_text = masker.mask(record.exc_text)
        if record.stack_info:
            record.stack_info = masker.mask(record.stack_info)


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
