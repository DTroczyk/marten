"""Script secrets: the provider interface and its first implementation, ``secrets.env``.

Secret values are never logged and never put into exception messages; only key names are.
"""

import asyncio
import logging
import re
from collections.abc import Collection
from pathlib import Path
from typing import Protocol

from marten.runner.errors import RunStartError

SECRETS_FILE = "secrets.env"
"""File in ``CONFIG_DIR`` with script secrets."""

_KEY_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_QUOTES = ("'", '"')

logger = logging.getLogger(__name__)


class MissingSecretsError(RunStartError):
    """Secrets listed in a manifest are not available; ``names`` lists their keys."""

    def __init__(self, names: Collection[str]) -> None:
        self.names = tuple(sorted(names))
        super().__init__(f"secret(s) not found: {', '.join(self.names)}")


class SecretProvider(Protocol):
    """Where the runner gets script secrets from."""

    async def get(self, names: Collection[str]) -> dict[str, str]:
        """The values of ``names``; raises :class:`MissingSecretsError` if any is missing."""
        ...


def _unquote(value: str) -> str:
    """Remove one pair of matching single or double quotes around ``value``."""
    if len(value) >= 2 and value[0] in _QUOTES and value[-1] == value[0]:
        return value[1:-1]
    return value


def parse_secrets(text: str, *, source: str = SECRETS_FILE) -> dict[str, str]:
    """Parse ``KEY=VALUE`` lines; blank lines and lines starting with ``#`` are ignored.

    Whitespace around keys and values is removed and one pair of surrounding quotes is
    stripped; there is no interpolation or escaping. Malformed lines and lines with a NUL
    character are skipped with a warning naming ``source`` and the line number, never the
    line's content. A repeated key
    keeps its last value.
    """
    secrets: dict[str, str] = {}
    # Only \n ends a line: splitlines() would also split on characters such as \x0c or \x85.
    for number, line in enumerate(text.split("\n"), start=1):
        stripped = line.rstrip("\r").strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "\0" in stripped:
            logger.warning("%s: line %d contains a NUL character and is ignored", source, number)
            continue
        key, separator, value = stripped.partition("=")
        key = key.strip()
        if not separator or not _KEY_RE.fullmatch(key):
            logger.warning("%s: line %d is not KEY=VALUE and is ignored", source, number)
            continue
        secrets[key] = _unquote(value.strip())
    return secrets


class SecretsEnvProvider:
    """Reads secrets from a ``secrets.env`` file on every request, so edits apply at once.

    A missing file means there are no secrets.
    """

    def __init__(self, path: Path) -> None:
        self._path = path

    def _read(self) -> dict[str, str]:
        try:
            # Bytes, not read_text(): universal newlines would also end lines at a lone \r.
            text = self._path.read_bytes().decode("utf-8-sig")
        except FileNotFoundError:
            return {}
        except UnicodeDecodeError:
            # The decode error quotes a byte of the file, which may belong to a secret.
            msg = f"{self._path} is not valid UTF-8"
            raise RunStartError(msg) from None
        except OSError as exc:
            msg = f"cannot read {self._path}: {exc.strerror}"
            raise RunStartError(msg) from None
        return parse_secrets(text, source=str(self._path))

    async def get(self, names: Collection[str]) -> dict[str, str]:
        """The values of ``names``; raises :class:`MissingSecretsError` naming missing keys.

        Raises :class:`RunStartError` when the file exists but cannot be read or decoded.
        """
        if not names:
            return {}
        available = await asyncio.to_thread(self._read)
        missing = [name for name in names if name not in available]
        if missing:
            raise MissingSecretsError(missing)
        return {name: available[name] for name in names}
