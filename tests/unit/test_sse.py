"""Tests for Server-Sent Events encoding."""

from marten.web.sse import KEEPALIVE_COMMENT, sse_event


def test_event_with_one_line() -> None:
    assert sse_event("end", "succeeded") == "event: end\ndata: succeeded\n\n"


def test_every_line_break_starts_a_new_data_field() -> None:
    encoded = sse_event("log", "one\ntwo\r\nthree\rfour")
    assert encoded == "event: log\ndata: one\ndata: two\ndata: three\ndata: four\n\n"


def test_text_cannot_end_the_event_or_add_fields() -> None:
    encoded = sse_event("log", "line\n\nevent: end\ndata: injected\n")
    assert encoded == (
        "event: log\ndata: line\ndata: \ndata: event: end\ndata: data: injected\ndata: \n\n"
    )
    assert encoded.count("\n\n") == 1


def test_empty_data_and_keepalive() -> None:
    assert sse_event("log", "") == "event: log\ndata: \n\n"
    assert KEEPALIVE_COMMENT.startswith(":")
    assert KEEPALIVE_COMMENT.endswith("\n\n")
