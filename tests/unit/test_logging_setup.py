"""Tests for the app's logging configuration."""

import logging
from collections.abc import Iterator

import pytest

from marten.logging_setup import configure_logging


@pytest.fixture
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    asyncssh_level = logging.getLogger("asyncssh").level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    logging.getLogger("asyncssh").setLevel(asyncssh_level)


@pytest.mark.usefixtures("restore_logging")
def test_asyncssh_commands_are_not_logged_at_info() -> None:
    configure_logging()
    assert logging.getLogger().getEffectiveLevel() == logging.INFO
    channel_logger = logging.getLogger("asyncssh.channel")
    assert not channel_logger.isEnabledFor(logging.INFO)
    assert channel_logger.isEnabledFor(logging.WARNING)
