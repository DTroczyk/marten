"""Tests for the mapping between run form fields and manifest parameters."""

from io import BytesIO
from pathlib import Path
from typing import Any

from starlette.datastructures import FormData, UploadFile

from marten.runner.params import ParamError, ParamErrorCode
from marten.web.run_form import FormField, form_fields, submitted_params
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
