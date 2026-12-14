"""Errors raised by the runner.

Subclasses of :class:`RunStartError` carry what a UI needs to explain the problem in the
user's language; their messages stay English (spec §10).
"""

from collections.abc import Collection


class RunStartError(Exception):
    """A run cannot be started; the message is safe to show and never contains secret values."""


class ShuttingDownError(RunStartError):
    """The app is shutting down and starts no more runs."""

    def __init__(self) -> None:
        super().__init__("the app is shutting down")


class UnsupportedTargetError(RunStartError):
    """No executor runs scripts on ``target``."""

    def __init__(self, target: str) -> None:
        self.target = target
        super().__init__(f"running scripts on {target!r} is not supported yet")


class ReservedSecretNamesError(RunStartError):
    """Secrets listed in a manifest would replace variables Marten sets; ``names`` lists them."""

    def __init__(self, names: Collection[str]) -> None:
        self.names = tuple(sorted(names))
        super().__init__(
            f"secret(s) {', '.join(self.names)} clash with variables set by Marten "
            "(TZ, UV_CACHE_DIR, UV_PYTHON_DOWNLOADS, RUN_*, PARAM_*); rename them"
        )


class UnmaskableSecretsError(RunStartError):
    """Secrets too short to be masked in output; ``names`` lists them."""

    def __init__(self, names: Collection[str], min_length: int) -> None:
        self.names = tuple(sorted(names))
        self.min_length = min_length
        super().__init__(
            f"secret(s) shorter than {min_length} characters cannot be masked"
            f" in output: {', '.join(self.names)}"
        )
