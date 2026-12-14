"""Database ids taken from URLs and query parameters."""

import re

MAX_DATABASE_ID = 2**63 - 1
"""Largest id a database integer column holds."""
_DATABASE_ID = re.compile(r"[0-9]{1,19}")


def parse_database_id(text: str) -> int | None:
    """``text`` as a positive 64-bit id, or ``None`` if it cannot be one.

    The length is checked before converting, so huge numbers never reach ``int()``.
    """
    if not _DATABASE_ID.fullmatch(text):
        return None
    value = int(text)
    return value if 1 <= value <= MAX_DATABASE_ID else None
