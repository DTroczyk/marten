"""Parsing of human-friendly durations such as ``30s``, ``15m``, ``2h`` or ``7d``."""

import re
from datetime import timedelta

DURATION_PATTERN = r"^[1-9][0-9]*[smhd]$"
"""Regular expression for a duration, as published in JSON Schemas."""

_DURATION_RE = re.compile(r"^(?P<value>[1-9][0-9]*)(?P<unit>[smhd])$")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400}


def parse_duration(text: str) -> timedelta:
    """Parse a duration made of a positive integer and one unit: ``s``, ``m``, ``h`` or ``d``.

    Raises ``ValueError`` for anything else, including zero, decimals and combined units.
    """
    match = _DURATION_RE.fullmatch(text.strip())
    if match is None:
        msg = f"invalid duration {text!r}; use a positive whole number with s, m, h or d, e.g. 15m"
        raise ValueError(msg)
    return timedelta(seconds=int(match["value"]) * _UNIT_SECONDS[match["unit"]])
