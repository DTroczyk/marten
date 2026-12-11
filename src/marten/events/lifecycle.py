"""Building the dispatcher from settings and running it for the app's lifetime."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from marten.config import SECRET_FIELDS, Settings
from marten.events.app_errors import AppErrorHandler
from marten.events.dispatcher import EventDispatcher
from marten.events.sinks import SINK_TYPES
from marten.masking import build_masker

logger = logging.getLogger(__name__)

APP_LOGGER = "marten"
"""Logger whose errors become ``AppError`` events."""


def _secret_settings(settings: Settings) -> dict[str, str]:
    """The app's own secret values by variable name, masked in events as a safety net."""
    secrets: dict[str, str] = {}
    for name in SECRET_FIELDS:
        value = getattr(settings, name)
        if value is not None:
            secrets[name.upper()] = value.get_secret_value()
    return secrets


def create_dispatcher(settings: Settings) -> EventDispatcher:
    """A dispatcher with one sink per name in ``EVENT_SINKS`` (validated by the settings)."""
    sinks = [SINK_TYPES[name].create(settings) for name in settings.event_sinks]
    if not sinks:
        return EventDispatcher([])
    masker, too_short = build_masker(_secret_settings(settings))
    for name in too_short:
        logger.warning("%s is too short to be masked in events", name)
    return EventDispatcher(sinks, masker)


@asynccontextmanager
async def running_events(settings: Settings) -> AsyncIterator[EventDispatcher]:
    """Start the dispatcher and the ``AppError`` handler; flush and stop both on exit."""
    dispatcher = create_dispatcher(settings)
    if not dispatcher.enabled:
        yield dispatcher
        return
    handler = AppErrorHandler(dispatcher)
    app_logger = logging.getLogger(APP_LOGGER)
    dispatcher.start()
    app_logger.addHandler(handler)
    try:
        yield dispatcher
    finally:
        app_logger.removeHandler(handler)
        await dispatcher.aclose()
