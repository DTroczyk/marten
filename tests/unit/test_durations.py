"""Tests for duration parsing."""

from datetime import timedelta

import pytest

from marten.durations import parse_duration


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("30s", timedelta(seconds=30)),
        ("15m", timedelta(minutes=15)),
        ("2h", timedelta(hours=2)),
        ("7d", timedelta(days=7)),
        (" 1h ", timedelta(hours=1)),
    ],
)
def test_parses_valid_durations(text: str, expected: timedelta) -> None:
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["", "0s", "1.5h", "10", "h", "1w", "1h30m", "-5m", "05m"])
def test_rejects_invalid_durations(text: str) -> None:
    with pytest.raises(ValueError, match="invalid duration"):
        parse_duration(text)


def test_accepts_the_longest_representable_duration() -> None:
    assert parse_duration(f"{timedelta.max.days}d") == timedelta(days=timedelta.max.days)


@pytest.mark.parametrize("text", ["1000000000d", "99999999999999d", "9" * 5000 + "s"])
def test_rejects_durations_too_long_to_represent(text: str) -> None:
    with pytest.raises(ValueError, match="duration is too long; the maximum is 999999999d"):
        parse_duration(text)
