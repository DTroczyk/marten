"""Replacing secret values with ``***`` before text is written or sent anywhere."""

import threading
from collections.abc import Iterable

MASK = "***"
"""What every occurrence of a secret value is replaced with."""

MIN_SECRET_LENGTH = 4
"""Shorter values are not masked: masking them would garble ordinary text."""


def escape_braces(text: str) -> str:
    """Escape ``text`` for use as literal text in a message template."""
    return text.replace("{", "{{").replace("}", "}}")


class Masker:
    """Masks a fixed set of secret values in text.

    Occurrences of different secrets may overlap; the whole covered span becomes one ``***``.
    Each line of a multi-line secret is masked on its own too, because output is
    processed line by line. A secret containing braces is also masked in its message-template
    form ({{ and }} doubled), so it cannot survive inside an escaped template. Values shorter
    than :data:`MIN_SECRET_LENGTH` are ignored.
    """

    __slots__ = ("_secrets",)

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        values: set[str] = set()
        for secret in secrets:
            values.add(secret)
            values.update(secret.splitlines())
        values.update([escape_braces(value) for value in values])
        self._secrets = tuple(
            sorted((v for v in values if len(v) >= MIN_SECRET_LENGTH), key=len, reverse=True)
        )

    def __bool__(self) -> bool:
        """Whether there is anything to mask."""
        return bool(self._secrets)

    def mask(self, text: str) -> str:
        """Return ``text`` with every occurrence of every secret replaced by ``***``."""
        covered = [False] * len(text)
        found = False
        for secret in self._secrets:
            start = text.find(secret)
            while start != -1:
                found = True
                covered[start : start + len(secret)] = [True] * len(secret)
                start = text.find(secret, start + 1)
        if not found:
            return text
        parts: list[str] = []
        for index, char in enumerate(text):
            if not covered[index]:
                parts.append(char)
            elif index == 0 or not covered[index - 1]:
                parts.append(MASK)
        return "".join(parts)


class SecretHold:
    """The values one holder put into a :class:`SecretsInUse`; :meth:`release` removes them."""

    __slots__ = ("_registry",)

    def __init__(self, registry: "SecretsInUse") -> None:
        self._registry: SecretsInUse | None = registry

    def release(self) -> None:
        """Take the values out of the registry; later calls do nothing."""
        registry, self._registry = self._registry, None
        if registry is not None:
            registry._release(self)


class SecretsInUse:
    """The secret values the app holds right now: fixed ones plus those of active runs.

    The app log is masked with them (:mod:`marten.logging_setup`), and so are ``AppError``
    events, because an error raised while a run is prepared or executed may quote that run's
    secrets. A run's values are held from when they are fetched until the run has ended.
    Thread-safe: log records may come from worker threads.
    """

    def __init__(self, fixed: Iterable[str] = ()) -> None:
        self._fixed = tuple(fixed)
        self._held: dict[SecretHold, tuple[str, ...]] = {}
        self._lock = threading.Lock()
        self._masker: Masker | None = None

    def hold(self, values: Iterable[str]) -> SecretHold:
        """Add ``values`` until the returned hold is released."""
        hold = SecretHold(self)
        with self._lock:
            self._held[hold] = tuple(values)
            self._masker = None
        return hold

    def _release(self, hold: SecretHold) -> None:
        with self._lock:
            del self._held[hold]
            self._masker = None

    def masker(self) -> Masker:
        """A masker for every value currently in use."""
        with self._lock:
            if self._masker is None:
                held = (v for values in self._held.values() for v in values)
                self._masker = Masker([*self._fixed, *held])
            return self._masker
