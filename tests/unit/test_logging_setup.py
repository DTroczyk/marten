"""Tests for the app's logging configuration."""

import io
import logging
from collections.abc import Iterator

import pytest

from marten.logging_setup import (
    QUIET_LOGGERS,
    UNFORMATTABLE_SUFFIX,
    UNMASKABLE_MESSAGE,
    SecretMaskingFilter,
    configure_logging,
    masked_app_log,
)
from marten.masking import MASK, SecretsInUse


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


SAMPLE = "logged-sample-value"  # neutral name: code scanning reads secret-named values as leaks


def masked_record(secrets: SecretsInUse, record: logging.LogRecord) -> logging.LogRecord:
    assert SecretMaskingFilter(secrets).filter(record)
    return record


def test_filter_masks_message_arguments_traceback_and_stack() -> None:
    secrets = SecretsInUse([SAMPLE])
    try:
        raise ValueError(SAMPLE)
    except ValueError as exc:
        exc_info = (ValueError, exc, exc.__traceback__)
    record = logging.LogRecord(
        "marten.x", logging.ERROR, __file__, 1, "got %s", (SAMPLE,), exc_info, sinfo=SAMPLE
    )
    masked_record(secrets, record)
    assert record.getMessage() == f"got {MASK}"
    assert record.exc_text is not None
    assert record.exc_text.endswith(f"ValueError: {MASK}")
    assert record.stack_info == MASK
    formatted = logging.Formatter().format(record)
    assert SAMPLE not in formatted


def test_filter_leaves_records_alone_without_secrets() -> None:
    plain = logging.LogRecord("marten.x", logging.INFO, __file__, 1, "n=%d", (1,), None)
    masked_record(SecretsInUse(), plain)
    assert (plain.msg, plain.args) == ("n=%d", (1,))


def test_unformattable_message_keeps_only_its_masked_template(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(SecretMaskingFilter(SecretsInUse([SAMPLE])))
    logger = logging.getLogger("marten.test_unformattable")
    logger.addHandler(handler)
    logger.propagate = False  # only this handler, which formats the record
    try:
        logger.error(f"{SAMPLE} n=%d", SAMPLE)
    finally:
        logger.removeHandler(handler)
        logger.propagate = True
    # Without the filter, Handler.handleError would print the arguments to stderr.
    output = stream.getvalue() + capsys.readouterr().err
    assert SAMPLE not in output
    assert output == f"{MASK} n=%d {UNFORMATTABLE_SUFFIX}\n"


def test_filter_failures_withhold_the_record_instead_of_raising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = SecretsInUse([SAMPLE])

    def broken_masker() -> None:
        raise RuntimeError(SAMPLE)

    monkeypatch.setattr(secrets, "masker", broken_masker)
    try:
        raise ValueError(SAMPLE)
    except ValueError as exc:
        exc_info = (ValueError, exc, exc.__traceback__)
    record = logging.LogRecord(
        "marten.x", logging.ERROR, __file__, 1, "got %s", (SAMPLE,), exc_info, sinfo=SAMPLE
    )
    masked_record(secrets, record)
    assert (record.msg, record.args) == (UNMASKABLE_MESSAGE, None)
    assert record.exc_text == UNMASKABLE_MESSAGE
    assert record.stack_info is None
    assert SAMPLE not in logging.Formatter().format(record)


def test_masked_app_log_masks_root_handlers_until_exit() -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    secrets = SecretsInUse()
    logger = logging.getLogger("marten.test_masked_app_log")
    try:
        with masked_app_log(secrets):
            hold = secrets.hold([SAMPLE])
            logger.warning("run secret %s", SAMPLE)
            hold.release()
            logger.warning("released %s", SAMPLE)
        assert handler.filters == []
    finally:
        root.removeHandler(handler)
    assert stream.getvalue() == f"run secret {MASK}\nreleased {SAMPLE}\n"
