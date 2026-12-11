"""Replacing secret values with ``***`` before text is written or sent anywhere."""

from collections.abc import Iterable, Mapping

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


def build_masker(secrets: Mapping[str, str]) -> tuple[Masker, list[str]]:
    """Build a masker from named secrets.

    Returns the masker and the names of non-empty values too short to be masked, so the
    caller can warn about them by name; the values themselves must never be logged.
    """
    too_short = [name for name, value in secrets.items() if 0 < len(value) < MIN_SECRET_LENGTH]
    return Masker(secrets.values()), too_short
