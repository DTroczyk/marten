"""Tests for the script summaries of the script list."""

from datetime import UTC, datetime
from pathlib import Path

from marten.manifest import ManifestError, ScriptEntry, load_manifest
from marten.web.scripts import summarize

NEXT = datetime(2026, 1, 11, 1, 30, tzinfo=UTC)


def valid_entry(tmp_path: Path, script_id: str) -> ScriptEntry:
    (tmp_path / "run.sh").write_text("true\n")
    data = {"name": "Job", "run": {"target": "local", "command": "run.sh"}}
    manifest = load_manifest(data, script_dir=tmp_path, host_names=())
    return ScriptEntry(id=script_id, path=tmp_path, manifest=manifest)


def test_next_run_comes_from_the_scheduler(tmp_path: Path) -> None:
    entries = [valid_entry(tmp_path, "job"), valid_entry(tmp_path, "manual")]
    summaries = summarize(entries, {}, {"job": NEXT}.get)
    assert [(s.entry.id, s.next_run, s.last_run) for s in summaries] == [
        ("job", NEXT, None),
        ("manual", None, None),
    ]


def test_invalid_manifest_shows_no_next_run(tmp_path: Path) -> None:
    invalid = ScriptEntry(
        id="job", path=tmp_path, manifest=None, errors=(ManifestError("run", "missing"),)
    )
    [summary] = summarize([invalid], {}, {"job": NEXT}.get)
    assert summary.next_run is None
