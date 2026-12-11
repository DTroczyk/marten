"""Standard library logging for the app's own messages (not script output)."""

import logging

LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def configure_logging() -> None:
    """Send app and server logs to stderr at INFO level in one format."""
    logging.basicConfig(level=logging.INFO, format=LOG_FORMAT, force=True)
