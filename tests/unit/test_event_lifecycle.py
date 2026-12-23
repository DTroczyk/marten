"""Tests for the AppError log handler and running the dispatcher from settings."""

import logging

import pytest

from marten.config import load_settings
from marten.events import lifecycle
from marten.events.app_errors import AppErrorHandler
from marten.events.dispatcher import EventDispatcher
from marten.events.model import EventLevel, EventType
from marten.events.sinks import SinkType
from marten.events.sinks.seq import SeqSink
from marten.masking import MASK, SecretsInUse
from tests.event_fakes import FakeSink


def log_error(name: str, message: str) -> None:
    try:
        raise ValueError("boom")  # the record needs a real traceback
    except ValueError:
        logging.getLogger(name).exception(message)


async def test_logged_exceptions_become_app_errors() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], interval=60)
    handler = AppErrorHandler(dispatcher)
    logger = logging.getLogger("marten.test_app_errors")
    logger.addHandler(handler)
    try:
        log_error("marten.test_app_errors", "Reload of %s failed")
        logger.error("no exception attached")
        logger.warning("not an error", exc_info=True)
    finally:
        logger.removeHandler(handler)
    dispatcher.start()
    await dispatcher.aclose()
    (event,) = sink.events
    assert event.type == EventType.APP_ERROR
    assert event.level == EventLevel.ERROR
    assert event.message_template == "Reload of %s failed"
    assert event.exception is not None
    assert event.exception.startswith("Traceback (most recent call last):")
    assert event.exception.endswith("ValueError: boom")


async def test_errors_from_the_events_package_are_ignored() -> None:
    sink = FakeSink()
    dispatcher = EventDispatcher([sink], interval=60)
    handler = AppErrorHandler(dispatcher)
    root = logging.getLogger("marten")
    root.addHandler(handler)
    try:
        log_error("marten.events", "dispatcher problem")
        log_error("marten.events.sinks.seq", "sink problem")
    finally:
        root.removeHandler(handler)
    dispatcher.start()
    await dispatcher.aclose()
    assert sink.events == []


def test_handler_failures_go_to_handle_error(monkeypatch: pytest.MonkeyPatch) -> None:
    handled: list[logging.LogRecord] = []
    handler = AppErrorHandler(EventDispatcher([FakeSink()]))
    monkeypatch.setattr(handler, "handleError", handled.append)
    record = logging.LogRecord("marten.x", logging.ERROR, __file__, 1, "%d", ("x",), None)
    record.exc_info = (ValueError, ValueError("x"), None)
    handler.emit(record)
    assert handled == [record]


async def test_running_events_wires_sinks_handler_and_masking(
    env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = FakeSink("seq")
    fake_types = {"seq": SinkType(required_settings=(), create=lambda _settings: sink)}
    monkeypatch.setattr(lifecycle, "SINK_TYPES", fake_types)
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    env.setenv("SEQ_API_KEY", "the-seq-api-key")
    app_logger = logging.getLogger("marten")
    handlers_before = list(app_logger.handlers)
    async with lifecycle.running_events(load_settings()) as dispatcher:
        assert dispatcher.enabled
        assert len(app_logger.handlers) == len(handlers_before) + 1
        log_error("marten.web", "leaked the-seq-api-key")
    assert app_logger.handlers == handlers_before
    assert sink.closed
    (event,) = sink.events
    assert event.message_template == "leaked ***"


async def test_running_events_without_sinks_changes_nothing(env: pytest.MonkeyPatch) -> None:
    app_logger = logging.getLogger("marten")
    handlers_before = list(app_logger.handlers)
    async with lifecycle.running_events(load_settings()) as dispatcher:
        assert not dispatcher.enabled
        assert app_logger.handlers == handlers_before


def test_create_dispatcher_builds_the_listed_sinks(env: pytest.MonkeyPatch) -> None:
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    env.setenv("SEQ_API_KEY", "seq-api-key-value")
    dispatcher = lifecycle.create_dispatcher(load_settings())
    assert dispatcher.enabled
    assert [type(c.sink) for c in dispatcher._channels] == [SeqSink]
    assert dispatcher._masker.mask("key seq-api-key-value") == "key ***"


def test_each_notify_url_is_masked_on_its_own(env: pytest.MonkeyPatch) -> None:
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    env.setenv("NOTIFY_URLS", "discord://hook-one/token-one, ntfy://topic-two")
    dispatcher = lifecycle.create_dispatcher(load_settings())
    masker = dispatcher._masker
    assert masker.mask("posting to ntfy://topic-two failed") == "posting to *** failed"
    assert masker.mask("discord://hook-one/token-one") == "***"


async def test_app_errors_are_masked_with_the_secrets_in_use(
    env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = FakeSink("seq")
    fake_types = {"seq": SinkType(required_settings=(), create=lambda _settings: sink)}
    monkeypatch.setattr(lifecycle, "SINK_TYPES", fake_types)
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    secrets = SecretsInUse()
    async with lifecycle.running_events(load_settings(), secrets):
        hold = secrets.hold(["script-secret-value"])
        try:
            raise RuntimeError("script-secret-value")  # the record needs a real traceback
        except RuntimeError:
            logging.getLogger("marten.runner").exception("run with script-secret-value failed")
        hold.release()
    (event,) = sink.events
    assert event.message_template == f"run with {MASK} failed"
    assert event.exception is not None
    assert event.exception.endswith(f"RuntimeError: {MASK}")
