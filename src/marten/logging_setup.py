"""Standard library logging for the app's own messages (not script output)."""

import logging

LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"

QUIET_LOGGERS = ("asyncssh",)
"""Libraries logged at WARNING only: asyncssh logs every remote command, including the
parameter values of host runs, and its connection details at INFO."""


def configure_logging() -> None:
    """Send app and server logs to stderr at INFO level in one format."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
