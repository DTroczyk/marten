"""Tests for the UTC timestamp column type."""

from datetime import UTC, datetime, timedelta, timezone

import pytest
from sqlalchemy.dialects import sqlite

from marten.db.types import UTCDateTime, utcnow

DIALECT = sqlite.dialect()
WARSAW_SUMMER = timezone(timedelta(hours=2))


def test_aware_datetime_is_stored_as_naive_utc() -> None:
    value = datetime(2026, 7, 1, 14, 30, tzinfo=WARSAW_SUMMER)
    assert UTCDateTime().process_bind_param(value, DIALECT) == datetime(2026, 7, 1, 12, 30)


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValueError, match="naive datetime"):
        UTCDateTime().process_bind_param(datetime(2026, 7, 1, 12, 30), DIALECT)


def test_stored_value_is_returned_as_aware_utc() -> None:
    result = UTCDateTime().process_result_value(datetime(2026, 7, 1, 12, 30), DIALECT)
    assert result == datetime(2026, 7, 1, 12, 30, tzinfo=UTC)
    assert result is not None
    assert result.tzinfo is UTC


def test_aware_stored_value_is_converted_to_utc() -> None:
    stored = datetime(2026, 7, 1, 14, 30, tzinfo=WARSAW_SUMMER)
    result = UTCDateTime().process_result_value(stored, DIALECT)
    assert result is not None
    assert result.tzinfo is UTC
    assert result == datetime(2026, 7, 1, 12, 30, tzinfo=UTC)


def test_null_passes_through() -> None:
    assert UTCDateTime().process_bind_param(None, DIALECT) is None
    assert UTCDateTime().process_result_value(None, DIALECT) is None


def test_utcnow_is_aware_utc() -> None:
    assert utcnow().tzinfo is UTC
