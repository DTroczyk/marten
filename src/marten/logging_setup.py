"""Standard library logging for the app's own messages (not script output)."""

import logging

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
