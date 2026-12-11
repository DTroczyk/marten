"""Tests for the exported JSON Schema of script.yaml."""

import json
from pathlib import Path

import pytest

from marten.manifest.schema import main, manifest_json_schema, render_manifest_schema

SCHEMA_FILE = Path(__file__).resolve().parents[2] / "docs" / "script-manifest.schema.json"


def test_committed_schema_is_up_to_date() -> None:
    committed = SCHEMA_FILE.read_text(encoding="utf-8")
    assert committed == render_manifest_schema(), "run `make schema` and commit the result"


def test_schema_forbids_unknown_fields_and_publishes_patterns() -> None:
    schema = manifest_json_schema()
    assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
    assert schema["additionalProperties"] is False
    assert schema["required"] == ["name", "run"]
    run = schema["$defs"]["RunSpec"]
    assert run["properties"]["target"]["pattern"] == "^[a-z][a-z0-9_-]*$"
    timeout = schema["properties"]["timeout"]
    assert timeout["type"] == "string"
    assert timeout["default"] == "1h"


def test_main_writes_file(tmp_path: Path) -> None:
    target = tmp_path / "schema.json"
    assert main([str(target)]) == 0
    assert json.loads(target.read_text(encoding="utf-8")) == manifest_json_schema()


def test_main_prints_to_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 0
    assert capsys.readouterr().out == render_manifest_schema()
