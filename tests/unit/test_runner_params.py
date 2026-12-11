"""Tests for run parameter checks, defaults and ``PARAM_*`` formatting."""

from pathlib import Path
from typing import Any

import pytest

from marten.manifest.model import ScriptManifest, load_manifest
from marten.runner.errors import RunStartError
from marten.runner.params import ParamValue, format_param, resolve_params

PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title", "type": "text", "default": "untitled"},
    {"name": "notes", "label": "Notes", "type": "textarea"},
    {"name": "count", "label": "Count", "type": "number", "default": 3},
    {"name": "dry_run", "label": "Dry run", "type": "checkbox"},
    {"name": "mode", "label": "Mode", "type": "select", "options": ["fast", "slow"]},
    {"name": "links", "label": "Links", "type": "textarea", "required": True},
]


@pytest.fixture
def manifest(tmp_path: Path) -> ScriptManifest:
    (tmp_path / "run.sh").write_text("true\n")
    data = {"name": "Demo", "run": {"target": "local", "command": "run.sh"}, "params": PARAMS}
    return load_manifest(data, script_dir=tmp_path, host_names=())


def test_missing_params_take_defaults(manifest: ScriptManifest) -> None:
    assert resolve_params(manifest, {"links": "a"}) == {
        "title": "untitled",
        "notes": "",
        "count": 3,
        "dry_run": False,
        "mode": "",
        "links": "a",
    }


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


def test_unknown_params_are_rejected(manifest: ScriptManifest) -> None:
    with pytest.raises(RunStartError, match="unknown parameter\\(s\\): extra, other"):
        resolve_params(manifest, {"links": "a", "other": "1", "extra": "2"})


def test_required_param_must_be_given(manifest: ScriptManifest) -> None:
    with pytest.raises(RunStartError, match="'links' is required"):
        resolve_params(manifest, {})


@pytest.mark.parametrize(
    ("name", "value", "message"),
    [
        ("dry_run", "true", "true or false"),
        ("count", "3", "a number"),
        ("count", True, "a number"),
        ("title", 5, "text"),
        ("title", "a\0b", "NUL"),
        ("mode", "medium", "one of the options"),
    ],
)
def test_wrong_values_are_rejected(
    manifest: ScriptManifest, name: str, value: ParamValue, message: str
) -> None:
    with pytest.raises(RunStartError, match=message):
        resolve_params(manifest, {"links": "a", name: value})


@pytest.mark.parametrize(
    ("value", "text"),
    [(True, "true"), (False, "false"), (3, "3"), (2.5, "2.5"), ("a b", "a b")],
)
def test_format_param(value: ParamValue, text: str) -> None:
    assert format_param(value) == text
