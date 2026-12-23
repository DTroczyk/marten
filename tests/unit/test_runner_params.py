"""Tests for run parameter checks, form parsing, defaults and ``PARAM_*`` formatting."""

import math
import time
from pathlib import Path
from typing import Any

import pytest

from marten.manifest.model import ScriptManifest, load_manifest
from marten.runner.errors import RunStartError
from marten.runner.params import (
    _DECIMAL,
    MAX_TOTAL_BYTES,
    MAX_VALUE_BYTES,
    InvalidParamsError,
    ParamError,
    ParamErrorCode,
    ParamValue,
    format_param,
    parse_form_params,
    resolve_params,
)

PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title", "type": "text", "default": "untitled"},
    {"name": "notes", "label": "Notes", "type": "textarea"},
    {"name": "count", "label": "Count", "type": "number", "default": 3},
    {"name": "dry_run", "label": "Dry run", "type": "checkbox"},
    {"name": "mode", "label": "Mode", "type": "select", "options": ["fast", "slow"]},
    {"name": "links", "label": "Links", "type": "textarea", "required": True},
]

DEFAULTS: dict[str, ParamValue] = {
    "title": "untitled",
    "notes": "",
    "count": 3,
    "dry_run": False,
    "mode": "",
    "links": "a",
}


def make_manifest(tmp_path: Path, params: list[dict[str, Any]]) -> ScriptManifest:
    (tmp_path / "run.sh").write_text("true\n")
    data = {"name": "Demo", "run": {"target": "local", "command": "run.sh"}, "params": params}
    return load_manifest(data, script_dir=tmp_path, host_names=())


@pytest.fixture
def manifest(tmp_path: Path) -> ScriptManifest:
    return make_manifest(tmp_path, PARAMS)


def errors_of(exc_info: pytest.ExceptionInfo[InvalidParamsError]) -> set[ParamError]:
    return set(exc_info.value.errors)


# --- resolve_params ------------------------------------------------------------------------


def test_missing_params_take_defaults(manifest: ScriptManifest) -> None:
    assert resolve_params(manifest, {"links": "a"}) == DEFAULTS


def test_given_values_are_kept(manifest: ScriptManifest) -> None:
    given: dict[str, ParamValue] = {
        "title": "T",
        "notes": "line 1\nline 2",
        "count": 2.5,
        "dry_run": True,
        "mode": "slow",
        "links": "x",
    }
    assert resolve_params(manifest, given) == given


def test_blank_optional_values_become_empty(manifest: ScriptManifest) -> None:
    given: dict[str, ParamValue] = {"title": "  ", "count": "", "mode": "", "links": "a"}
    resolved = resolve_params(manifest, given)
    assert (resolved["title"], resolved["count"], resolved["mode"]) == ("", "", "")


def test_unknown_params_are_rejected(manifest: ScriptManifest) -> None:
    with pytest.raises(RunStartError, match="unknown parameter\\(s\\): extra, other"):
        resolve_params(manifest, {"links": "a", "other": "1", "extra": "2"})


@pytest.mark.parametrize("value", [None, "", " \n "])
def test_required_param_must_be_given(manifest: ScriptManifest, value: str | None) -> None:
    given: dict[str, ParamValue] = {} if value is None else {"links": value}
    with pytest.raises(InvalidParamsError, match="'links' is required") as exc_info:
        resolve_params(manifest, given)
    assert exc_info.value.errors == (ParamError("links", ParamErrorCode.REQUIRED),)


def test_required_checkbox_must_be_checked(tmp_path: Path) -> None:
    params = [{"name": "ready", "label": "Ready", "type": "checkbox", "required": True}]
    manifest = make_manifest(tmp_path, params)
    assert resolve_params(manifest, {"ready": True}) == {"ready": True}
    for given in ({}, {"ready": False}):
        with pytest.raises(InvalidParamsError, match="'ready' is required"):
            resolve_params(manifest, given)


@pytest.mark.parametrize(
    ("name", "value", "code", "message"),
    [
        ("dry_run", "true", ParamErrorCode.NOT_BOOLEAN, "true or false"),
        ("count", "3", ParamErrorCode.NOT_NUMBER, "a number"),
        ("count", True, ParamErrorCode.NOT_NUMBER, "a number"),
        ("count", math.nan, ParamErrorCode.NOT_FINITE, "finite"),
        ("count", -math.inf, ParamErrorCode.NOT_FINITE, "finite"),
        ("title", 5, ParamErrorCode.NOT_TEXT, "text"),
        ("title", "a\0b", ParamErrorCode.NUL_CHARACTER, "NUL"),
        ("title", "a\ud800b", ParamErrorCode.INVALID_TEXT, "lone surrogates"),
        ("title", "\udfff" * MAX_VALUE_BYTES, ParamErrorCode.INVALID_TEXT, "lone surrogates"),
        ("links", "\ud83d", ParamErrorCode.INVALID_TEXT, "lone surrogates"),
        ("mode", "fast\udc00", ParamErrorCode.INVALID_TEXT, "lone surrogates"),
        ("mode", "medium", ParamErrorCode.NOT_AN_OPTION, "one of the options"),
    ],
)
def test_wrong_values_are_rejected(
    manifest: ScriptManifest, name: str, value: ParamValue, code: ParamErrorCode, message: str
) -> None:
    with pytest.raises(InvalidParamsError, match=message) as exc_info:
        resolve_params(manifest, {"links": "a", name: value})
    assert exc_info.value.errors == (ParamError(name, code),)


def test_every_problem_is_reported(manifest: ScriptManifest) -> None:
    with pytest.raises(InvalidParamsError) as exc_info:
        resolve_params(manifest, {"count": "x", "mode": "medium", "other": 1})
    assert errors_of(exc_info) == {
        ParamError("other", ParamErrorCode.UNKNOWN),
        ParamError("count", ParamErrorCode.NOT_NUMBER),
        ParamError("mode", ParamErrorCode.NOT_AN_OPTION),
        ParamError("links", ParamErrorCode.REQUIRED),
    }
    assert str(exc_info.value) == (
        "unknown parameter(s): other; parameter 'count' must be a number; "
        "parameter 'mode' must be one of the options; parameter 'links' is required"
    )


# --- parse_form_params ---------------------------------------------------------------------


def test_form_values_are_typed(manifest: ScriptManifest) -> None:
    form = {
        "title": "T",
        "notes": "line 1\r\nline 2",
        "count": " 7 ",
        "dry_run": "true",
        "mode": "slow",
        "links": "x",
    }
    assert parse_form_params(manifest, form) == {
        "title": "T",
        "notes": "line 1\nline 2",
        "count": 7,
        "dry_run": True,
        "mode": "slow",
        "links": "x",
    }


def test_form_fields_left_out_take_defaults(manifest: ScriptManifest) -> None:
    assert parse_form_params(manifest, {"links": "a"}) == DEFAULTS


def test_empty_form_fields_have_no_value(manifest: ScriptManifest) -> None:
    form = {"title": "", "notes": "", "count": "", "mode": "", "links": "a"}
    resolved = parse_form_params(manifest, form)
    assert resolved == DEFAULTS | {"title": "", "count": ""}


def test_absent_checkbox_is_unchecked(tmp_path: Path) -> None:
    params = [{"name": "on", "label": "On", "type": "checkbox", "default": True}]
    manifest = make_manifest(tmp_path, params)
    assert parse_form_params(manifest, {}) == {"on": False}
    assert parse_form_params(manifest, {"on": "false"}) == {"on": False}
    assert parse_form_params(manifest, {"on": "true"}) == {"on": True}


@pytest.mark.parametrize(
    ("text", "number"),
    [("3", 3), ("-12", -12), ("+4", 4), ("2.5", 2.5), (".5", 0.5), ("1e3", 1000.0), ("7.", 7.0)],
)
def test_form_numbers(manifest: ScriptManifest, text: str, number: float) -> None:
    resolved = parse_form_params(manifest, {"count": text, "links": "a"})
    assert resolved["count"] == number
    assert type(resolved["count"]) is type(number)


@pytest.mark.parametrize(
    ("name", "text", "code"),
    [
        ("count", "abc", ParamErrorCode.NOT_NUMBER),
        ("count", "2,5", ParamErrorCode.NOT_NUMBER),
        ("count", "1_000", ParamErrorCode.NOT_NUMBER),
        ("count", "nan", ParamErrorCode.NOT_NUMBER),
        ("count", "inf", ParamErrorCode.NOT_NUMBER),
        ("count", "0x10", ParamErrorCode.NOT_NUMBER),
        ("count", "9" * 65, ParamErrorCode.NOT_NUMBER),
        ("count", "1e999", ParamErrorCode.NOT_FINITE),
        ("dry_run", "on", ParamErrorCode.NOT_BOOLEAN),
        ("mode", "medium", ParamErrorCode.NOT_AN_OPTION),
        ("title", "a\0b", ParamErrorCode.NUL_CHARACTER),
        ("title", "a\ud800b", ParamErrorCode.INVALID_TEXT),
        ("links", "  ", ParamErrorCode.REQUIRED),
    ],
)
def test_wrong_form_values_are_rejected(
    manifest: ScriptManifest, name: str, text: str, code: ParamErrorCode
) -> None:
    form = {"links": "a"} | {name: text}
    with pytest.raises(InvalidParamsError) as exc_info:
        parse_form_params(manifest, form)
    assert exc_info.value.errors == (ParamError(name, code),)


def test_form_reports_every_problem(manifest: ScriptManifest) -> None:
    with pytest.raises(InvalidParamsError) as exc_info:
        parse_form_params(manifest, {"count": "x", "dry_run": "yes", "other": "1"})
    assert errors_of(exc_info) == {
        ParamError("count", ParamErrorCode.NOT_NUMBER),
        ParamError("dry_run", ParamErrorCode.NOT_BOOLEAN),
        ParamError("other", ParamErrorCode.UNKNOWN),
        ParamError("links", ParamErrorCode.REQUIRED),
    }


def test_form_values_pass_resolve_params(manifest: ScriptManifest) -> None:
    """The runner checks the values again; what the form accepts must pass."""
    resolved = parse_form_params(manifest, {"count": "", "links": "a"})
    assert resolve_params(manifest, resolved) == resolved


def test_text_values_are_limited_in_utf8_bytes(manifest: ScriptManifest) -> None:
    longest = "ż" * (MAX_VALUE_BYTES // 2)
    assert resolve_params(manifest, {"links": longest})["links"] == longest
    with pytest.raises(InvalidParamsError) as exc_info:
        resolve_params(manifest, {"links": longest + "x"})
    assert exc_info.value.errors == (ParamError("links", ParamErrorCode.TOO_LONG),)
    assert str(exc_info.value) == "parameter 'links' must not be longer than 32 KiB"


def test_values_are_limited_together(manifest: ScriptManifest) -> None:
    half = "x" * (MAX_TOTAL_BYTES // 2)
    with pytest.raises(InvalidParamsError) as exc_info:
        resolve_params(manifest, {"links": half, "title": half})
    assert exc_info.value.errors == (ParamError(None, ParamErrorCode.TOTAL_TOO_LONG),)
    assert str(exc_info.value) == "the parameter values must not be longer than 64 KiB together"


def test_unknown_error_text() -> None:
    assert str(ParamError("x", ParamErrorCode.UNKNOWN)) == "parameter 'x' is unknown"


@pytest.mark.parametrize("text", ["1" * 100_000 + "x", "1" * 100_000, "1." + "1" * 100_000 + "e"])
def test_long_number_text_is_rejected_quickly(manifest: ScriptManifest, text: str) -> None:
    started = time.perf_counter()
    with pytest.raises(InvalidParamsError) as exc_info:
        parse_form_params(manifest, {"count": text, "links": "a"})
    assert time.perf_counter() - started < 0.5
    assert exc_info.value.errors == (ParamError("count", ParamErrorCode.NOT_NUMBER),)


def test_decimal_pattern_is_linear() -> None:
    started = time.perf_counter()
    assert _DECIMAL.fullmatch("1" * 100_000 + "x") is None
    assert time.perf_counter() - started < 0.5


@pytest.mark.parametrize(
    ("value", "text"),
    [(True, "true"), (False, "false"), (3, "3"), (2.5, "2.5"), ("a b", "a b")],
)
def test_format_param(value: ParamValue, text: str) -> None:
    assert format_param(value) == text
