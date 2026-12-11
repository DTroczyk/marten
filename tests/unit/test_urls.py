"""Tests for redirect target validation."""

import pytest

from marten.web.urls import MAX_REDIRECT_LENGTH, safe_redirect_path


@pytest.mark.parametrize(
    ("value", "base_path"),
    [
        ("/", ""),
        ("/runs?page=2", ""),
        ("/marten", "/marten"),
        ("/marten/", "/marten"),
        ("/marten/scripts/recipes#runs", "/marten"),
        ("/marten/a%20b", "/marten"),
    ],
)
def test_same_origin_paths_are_accepted(value: str, base_path: str) -> None:
    assert safe_redirect_path(value, base_path) == value


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "runs",
        "//evil.example/",
        "/\\evil.example",
        "\\\\evil.example",
        "https://evil.example/",
        "javascript:alert(1)",
        "/marten\t/x",
        "/marten/\r\nSet-Cookie: x=1",
        "/marten/\x7f",
        "/marten/../admin",
        "/marten/%2e%2e/admin",
        "/marten/./x",
        "/martenx",
        "/other",
        "/" + "a" * MAX_REDIRECT_LENGTH,
    ],
)
def test_unsafe_targets_are_rejected(value: str | None) -> None:
    assert safe_redirect_path(value, "/marten") is None


def test_without_base_path_any_local_path_is_allowed() -> None:
    assert safe_redirect_path("/other", "") == "/other"
    assert safe_redirect_path("//evil.example", "") is None
