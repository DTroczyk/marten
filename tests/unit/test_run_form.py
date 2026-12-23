"""Tests for the mapping between run form fields and manifest parameters."""

from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from starlette.datastructures import FormData, UploadFile
from starlette.requests import Request

from marten.runner.errors import (
    ReservedSecretNamesError,
    RunStartError,
    ShuttingDownError,
    UnmaskableSecretsError,
    UnsupportedTargetError,
)
from marten.runner.params import InvalidParamsError, ParamError, ParamErrorCode
from marten.runner.secrets import MissingSecretsError
from marten.web.i18n import LOCALES_DIR, I18n, load_catalogs
from marten.web.rendering import create_templates
from marten.web.run_form import FormField, FormProblem, form_fields, form_problems, submitted_params
from tests.unit.test_runner_params import make_manifest

PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title", "type": "text", "default": "untitled"},
    {"name": "count", "label": "Count", "type": "number", "default": 2.5},
    {"name": "dry_run", "label": "Dry run", "type": "checkbox", "default": True},
    {"name": "mode", "label": "Mode", "type": "select", "options": ["fast", "slow"]},
]


def test_submitted_params_strip_the_prefix() -> None:
    upload = UploadFile(file=BytesIO(b"data"), filename="f.txt")
    form = FormData(
        [
            ("csrf_token", "t"),
            ("param.title", "T"),
            ("param.csrf_token", "x"),
            ("param.file", upload),
            ("title", "ignored"),
        ]
    )
    assert submitted_params(form) == {"title": "T", "csrf_token": "x"}


def test_fields_show_manifest_defaults(tmp_path: Path) -> None:
    fields = form_fields(make_manifest(tmp_path, PARAMS))
    shown = [(field.param.name, field.value, field.checked, field.error) for field in fields]
    assert shown == [
        ("title", "untitled", False, None),
        ("count", "2.5", False, None),
        ("dry_run", "", True, None),
        ("mode", "", False, None),
    ]


def test_fields_show_submitted_values_and_errors(tmp_path: Path) -> None:
    manifest = make_manifest(tmp_path, PARAMS)
    errors = [ParamError("count", ParamErrorCode.NOT_NUMBER)]
    fields = form_fields(manifest, {"title": "", "count": "x", "mode": "slow"}, errors)
    assert fields == [
        FormField(manifest.params[0], "", checked=False),
        FormField(manifest.params[1], "x", checked=False, error=ParamErrorCode.NOT_NUMBER),
        FormField(manifest.params[2], "", checked=False),
        FormField(manifest.params[3], "slow", checked=False),
    ]


@pytest.mark.parametrize(
    ("error", "problem"),
    [
        (MissingSecretsError(["B", "A"]), FormProblem("missing_secrets", "A, B")),
        (UnmaskableSecretsError(["K"], 4), FormProblem("unmaskable_secrets", "K", 4)),
        (ReservedSecretNamesError(["TZ"]), FormProblem("reserved_secrets", "TZ")),
        (UnsupportedTargetError("nas"), FormProblem("unsupported_target", "nas")),
        (ShuttingDownError(), FormProblem("shutting_down")),
        (RunStartError("boom"), FormProblem("other", detail="boom")),
    ],
)
def test_start_errors_become_problems(error: RunStartError, problem: FormProblem) -> None:
    assert form_problems(error, []) == [problem]


def test_param_errors_without_a_field_become_problems(tmp_path: Path) -> None:
    fields = form_fields(make_manifest(tmp_path, PARAMS))
    error = InvalidParamsError(
        [
            ParamError("count", ParamErrorCode.NOT_NUMBER),
            ParamError("zeta", ParamErrorCode.UNKNOWN),
            ParamError("alpha", ParamErrorCode.UNKNOWN),
            ParamError(None, ParamErrorCode.TOTAL_TOO_LONG),
        ]
    )
    assert form_problems(error, fields) == [
        FormProblem("unknown_params", "alpha, zeta"),
        FormProblem("params_too_long", number=64),
    ]
    assert form_problems(InvalidParamsError([error.errors[0]]), fields) == []


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("en", "Remove the characters that are not valid text."),
        ("pl", "Usuń znaki, które nie są poprawnym tekstem."),
    ],
)
def test_invalid_text_error_is_translated(language: str, expected: str) -> None:
    i18n = I18n(load_catalogs(LOCALES_DIR), "en", ZoneInfo("UTC"))
    app = SimpleNamespace(state=SimpleNamespace(i18n=i18n))
    cookie = (b"cookie", f"marten_lang={language}".encode())
    request = Request({"type": "http", "method": "GET", "headers": [cookie], "app": app})
    template = create_templates().env.from_string(
        '{% from "_labels.html" import param_error with context %}{{ param_error(code, 32) }}'
    )
    assert template.render(request=request, code=ParamErrorCode.INVALID_TEXT) == expected
