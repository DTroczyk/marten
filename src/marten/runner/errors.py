"""Errors raised by the runner."""


class RunStartError(Exception):
    """A run cannot be started; the message is safe to show and never contains secret values."""
