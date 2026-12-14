"""Tests for reading database ids from URL and query text."""

import pytest

from marten.web.ids import MAX_DATABASE_ID, parse_database_id


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1", 1), ("42", 42), ("007", 7), (str(MAX_DATABASE_ID), MAX_DATABASE_ID)],
)
def test_positive_64_bit_ids_are_taken(text: str, expected: int) -> None:
    assert parse_database_id(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "0",
        "-1",
        "+1",
        " 1",
        "1 ",
        "1e3",
        "abc",
        "٣",  # a digit, but not an ASCII one
        str(MAX_DATABASE_ID + 1),
        "1" * 20,
        "1" * 5000,  # beyond Python's int() digit limit: must not raise
    ],
)
def test_text_that_cannot_be_an_id_is_none(text: str) -> None:
    assert parse_database_id(text) is None
