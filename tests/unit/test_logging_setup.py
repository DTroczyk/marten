"""Tests for the app's logging configuration."""

import logging
from collections.abc import Iterator

import pytest

from marten.logging_setup import QUIET_LOGGERS, configure_logging


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    quiet_levels = {name: logging.getLogger(name).level for name in QUIET_LOGGERS}
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    for name, quiet_level in quiet_levels.items():
        logging.getLogger(name).setLevel(quiet_level)


@pytest.mark.usefixtures("restore_logging")
def test_asyncssh_commands_are_not_logged_at_info() -> None:
    configure_logging()
    assert logging.getLogger().getEffectiveLevel() == logging.INFO
    channel_logger = logging.getLogger("asyncssh.channel")
    assert not channel_logger.isEnabledFor(logging.INFO)
    assert channel_logger.isEnabledFor(logging.WARNING)


@pytest.mark.usefixtures("restore_logging")
@pytest.mark.parametrize("name", ["httpx", "httpcore", "httpcore.http11"])
def test_seq_requests_are_not_logged_at_info(name: str) -> None:
    configure_logging()
    http_logger = logging.getLogger(name)
    assert http_logger.getEffectiveLevel() == logging.WARNING
    assert not http_logger.isEnabledFor(logging.INFO)
