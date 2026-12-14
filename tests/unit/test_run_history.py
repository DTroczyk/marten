"""Tests for the run list filters and the parameters shown on the run page."""

import pytest

from marten.db.models import RunStatus
from marten.masking import MASK, Masker
from marten.web.ids import MAX_DATABASE_ID
from marten.web.run_history import (
    RunFilters,
    ShownParam,
    parse_run_filters,
    shown_params,
)

SCRIPTS = ("backup", "hello")


def test_no_query_means_no_filters() -> None:
    filters = parse_run_filters({}, SCRIPTS)
    assert filters == RunFilters()
    assert not filters.active
    assert filters.query() == {}


def test_known_values_are_taken() -> None:
    filters = parse_run_filters({"script": "hello", "status": "timed_out", "before": "42"}, SCRIPTS)
    assert filters == RunFilters("hello", RunStatus.TIMED_OUT, 42)
    assert filters.active
    assert filters.query() == {"script": "hello", "status": "timed_out"}
    assert filters.query(before=7) == {"script": "hello", "status": "timed_out", "before": "7"}


@pytest.mark.parametrize(
    "query",
    [
        {"script": "nope", "status": "done", "before": "abc"},
        {"script": "", "status": "", "before": ""},
        {"script": "HELLO", "status": "Failed", "before": "0"},
        {"before": "-5"},
        {"before": "1e3"},
        {"before": "٣"},  # a digit, but not an ASCII one
        {"before": str(MAX_DATABASE_ID + 1)},
        {"before": "1" * 5000},
        {"status": "RunStatus.FAILED"},
    ],
)
def test_values_that_do_not_fit_are_ignored(query: dict[str, str]) -> None:
    assert parse_run_filters(query, SCRIPTS) == RunFilters()


def test_largest_run_id_is_taken() -> None:
    assert parse_run_filters({"before": str(MAX_DATABASE_ID)}, SCRIPTS).before == MAX_DATABASE_ID


def test_paging_alone_is_not_an_active_filter() -> None:
    assert not RunFilters(before=10).active


def test_params_are_shown_as_their_variable_text_with_secrets_masked() -> None:
    params = {"title": "uses hunter2-token here", "count": 3, "ratio": 2.5, "dry": True, "x": ""}
    shown = shown_params(params, Masker(["hunter2-token"]))
    assert shown == [
        ShownParam("title", f"uses {MASK} here"),
        ShownParam("count", "3"),
        ShownParam("ratio", "2.5"),
        ShownParam("dry", "true"),
        ShownParam("x", ""),
    ]


def test_unexpected_stored_values_are_shown_masked_as_text() -> None:
    shown = shown_params({"odd": ["hunter2-token"]}, Masker(["hunter2-token"]))
    assert shown == [ShownParam("odd", f"['{MASK}']")]
