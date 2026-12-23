"""Building the dispatcher from settings and running it for the app's lifetime."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from marten.config import Settings, secret_setting_values
from marten.events.app_errors import AppErrorHandler
from marten.events.dispatcher import EventDispatcher
from marten.events.sinks import SINK_TYPES
from marten.masking import Masker, SecretsInUse

APP_LOGGER = "marten"
"""Logger whose errors become ``AppError`` events."""


def create_dispatcher(settings: Settings) -> EventDispatcher:
    """A dispatcher with one sink per name in ``EVENT_SINKS`` (validated by the settings)."""
    sinks = [SINK_TYPES[name].create(settings) for name in settings.event_sinks]
    if not sinks:
        return EventDispatcher([])
    # Secret settings are long enough to be masked: their validators enforce it.
    return EventDispatcher(sinks, Masker(secret_setting_values(settings).values()))


@asynccontextmanager
async def running_events(
    settings: Settings, secrets: SecretsInUse | None = None
) -> AsyncIterator[EventDispatcher]:
    """Start the dispatcher and the ``AppError`` handler; flush and stop both on exit.

    With ``secrets``, ``AppError`` events are masked with the secrets in use too.
    """
    dispatcher = create_dispatcher(settings)
    if not dispatcher.enabled:
        yield dispatcher
        return
    handler = AppErrorHandler(dispatcher, secrets)
    app_logger = logging.getLogger(APP_LOGGER)
    dispatcher.start()
    app_logger.addHandler(handler)
    try:
        yield dispatcher
    finally:
        app_logger.removeHandler(handler)
        await dispatcher.aclose()
