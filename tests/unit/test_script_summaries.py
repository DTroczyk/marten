"""Tests for the next scheduled run shown in the script list."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from marten.config import Settings, load_settings
from marten.manifest import ManifestError, ScriptEntry, load_manifest
from marten.web.scripts import next_scheduled_run

NOW = datetime(2026, 1, 10, 12, tzinfo=UTC)
NEXT_CRON = datetime(2026, 1, 11, 1, 30, tzinfo=UTC)  # 02:30 in Europe/Warsaw


@pytest.fixture
def settings(env: pytest.MonkeyPatch) -> Settings:
    env.setenv("TZ", "Europe/Warsaw")
    return load_settings()


def entry(tmp_path: Path, cron: str | None) -> ScriptEntry:
    (tmp_path / "run.sh").write_text("true\n")
    data: dict[str, object] = {"name": "Job", "run": {"target": "local", "command": "run.sh"}}
    if cron is not None:
        data["schedule"] = {"cron": cron}
    manifest = load_manifest(data, script_dir=tmp_path, host_names=())
    return ScriptEntry(id="job", path=tmp_path, manifest=manifest)


def test_cron_only(tmp_path: Path, settings: Settings) -> None:
    assert next_scheduled_run(entry(tmp_path, "30 2 * * *"), settings, NOW, None) == NEXT_CRON


def test_earlier_one_time_run_wins(tmp_path: Path, settings: Settings) -> None:
    one_time = NEXT_CRON - timedelta(hours=1)
    assert next_scheduled_run(entry(tmp_path, "30 2 * * *"), settings, NOW, one_time) == one_time
    later = NEXT_CRON + timedelta(hours=1)
    assert next_scheduled_run(entry(tmp_path, "30 2 * * *"), settings, NOW, later) == NEXT_CRON


def test_one_time_run_without_cron(tmp_path: Path, settings: Settings) -> None:
    one_time = NOW + timedelta(days=3)
    assert next_scheduled_run(entry(tmp_path, None), settings, NOW, one_time) == one_time
    assert next_scheduled_run(entry(tmp_path, None), settings, NOW, None) is None


def test_invalid_manifest_is_never_scheduled(tmp_path: Path, settings: Settings) -> None:
    invalid = ScriptEntry(
        id="job", path=tmp_path, manifest=None, errors=(ManifestError("run", "missing"),)
    )
    assert next_scheduled_run(invalid, settings, NOW, NOW + timedelta(hours=1)) is None
