"""Tests for retention: keeping the newest runs of a script, deleting rows and folders."""

import asyncio
import logging
import shutil
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.db.models import Run, RunStatus, RunTrigger
from marten.logs.paths import log_path, run_folder
from marten.logs.retention import apply_retention, remove_run_folder

type Sessionmaker = async_sessionmaker[AsyncSession]


@pytest.fixture
async def sessionmaker(tmp_path: Path) -> AsyncIterator[Sessionmaker]:
    await asyncio.to_thread(upgrade_database, tmp_path)
    engine = create_engine(database_url(tmp_path))
    yield create_sessionmaker(engine)
    await engine.dispose()


async def add_runs(
    sessionmaker: Sessionmaker, data_dir: Path, script_id: str, statuses: list[RunStatus]
) -> list[int]:
    """Insert runs with these statuses (oldest first), each with a log and an output file."""
    runs = [
        Run(script_id=script_id, trigger=RunTrigger.CRON, target="local", status=status)
        for status in statuses
    ]
    async with sessionmaker() as session:
        session.add_all(runs)
        await session.commit()
    for run in runs:
        folder = run_folder(data_dir, script_id, run.id)
        (folder / "output").mkdir(parents=True)
        (folder / "output" / "result.csv").write_text("a,b\n")
        log_path(data_dir, script_id, run.id).write_text("log\n")
    return [run.id for run in runs]


async def remaining(sessionmaker: Sessionmaker, script_id: str) -> list[int]:
    async with sessionmaker() as session:
        result = await session.scalars(select(Run.id).where(Run.script_id == script_id))
        return sorted(result)


async def test_keeps_the_newest_finished_runs_and_deletes_the_rest(
    tmp_path: Path, sessionmaker: Sessionmaker
) -> None:
    statuses = [
        RunStatus.SUCCEEDED,
        RunStatus.FAILED,
        RunStatus.SKIPPED,
        RunStatus.TIMED_OUT,
        RunStatus.SKIPPED,
    ]
    ids = await add_runs(sessionmaker, tmp_path, "nightly", statuses)
    other = await add_runs(sessionmaker, tmp_path, "other", [RunStatus.SUCCEEDED] * 3)

    await apply_retention(sessionmaker, tmp_path, "nightly", 2)

    assert await remaining(sessionmaker, "nightly") == ids[-2:]
    for run_id in ids[:3]:
        assert not run_folder(tmp_path, "nightly", run_id).exists()
    for run_id in ids[-2:]:
        assert log_path(tmp_path, "nightly", run_id).is_file()
    assert await remaining(sessionmaker, "other") == other


async def test_running_and_queued_runs_are_never_deleted_nor_counted(
    tmp_path: Path, sessionmaker: Sessionmaker
) -> None:
    statuses = [
        RunStatus.RUNNING,
        RunStatus.SUCCEEDED,
        RunStatus.QUEUED,
        RunStatus.INTERRUPTED,
        RunStatus.SKIPPED,
    ]
    ids = await add_runs(sessionmaker, tmp_path, "busy", statuses)

    await apply_retention(sessionmaker, tmp_path, "busy", 1)

    assert await remaining(sessionmaker, "busy") == [ids[0], ids[2], ids[4]]
    assert run_folder(tmp_path, "busy", ids[0]).is_dir()
    assert not run_folder(tmp_path, "busy", ids[1]).exists()


async def test_runs_without_a_folder_are_deleted(
    tmp_path: Path, sessionmaker: Sessionmaker
) -> None:
    ids = await add_runs(sessionmaker, tmp_path, "skips", [RunStatus.SKIPPED] * 3)
    shutil.rmtree(run_folder(tmp_path, "skips", ids[0]))
    await apply_retention(sessionmaker, tmp_path, "skips", 1)
    assert await remaining(sessionmaker, "skips") == ids[-1:]


async def test_folder_reached_through_a_symlink_is_refused(
    tmp_path: Path, sessionmaker: Sessionmaker, caplog: pytest.LogCaptureFixture
) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "precious.txt").write_text("keep me")
    ids = await add_runs(sessionmaker, tmp_path, "linked", [RunStatus.SUCCEEDED] * 2)
    folder = run_folder(tmp_path, "linked", ids[0])
    shutil.rmtree(folder)
    folder.symlink_to(outside, target_is_directory=True)

    with caplog.at_level(logging.ERROR):
        await apply_retention(sessionmaker, tmp_path, "linked", 1)

    assert (outside / "precious.txt").read_text() == "keep me"
    assert folder.is_symlink()
    assert "Refusing to delete run folder" in caplog.text
    assert await remaining(sessionmaker, "linked") == ids[-1:]


def test_script_folder_through_a_symlink_or_odd_ids_are_refused(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    (outside / "7").mkdir(parents=True)
    runs = tmp_path / "data" / "runs"
    runs.mkdir(parents=True)
    (runs / "linked").symlink_to(outside, target_is_directory=True)
    (tmp_path / "data" / "5").mkdir()

    assert not remove_run_folder(tmp_path / "data", "linked", 7)
    assert not remove_run_folder(tmp_path / "data", "..", 5)
    assert not remove_run_folder(tmp_path / "data", "a/b", 5)
    assert (outside / "7").is_dir()
    assert (tmp_path / "data" / "5").is_dir()


def test_removing_a_missing_folder_succeeds(tmp_path: Path) -> None:
    assert remove_run_folder(tmp_path, "gone", 1)


async def test_deletion_errors_are_logged_and_never_raised(
    tmp_path: Path,
    sessionmaker: Sessionmaker,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ids = await add_runs(sessionmaker, tmp_path, "stuck", [RunStatus.SUCCEEDED] * 3)

    def fail(path: Path) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", fail)
    with caplog.at_level(logging.WARNING):
        await apply_retention(sessionmaker, tmp_path, "stuck", 1)

    assert await remaining(sessionmaker, "stuck") == ids[-1:]
    assert caplog.text.count("Cannot delete run folder") == 2


async def test_database_errors_are_logged_and_never_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # No migrations: the runs table does not exist.
    engine = create_engine(database_url(tmp_path))
    try:
        with caplog.at_level(logging.ERROR):
            await apply_retention(create_sessionmaker(engine), tmp_path, "nightly", 1)
    finally:
        await engine.dispose()
    assert "Deleting old runs of nightly failed" in caplog.text


async def test_folders_without_a_row_are_swept(tmp_path: Path, sessionmaker: Sessionmaker) -> None:
    ids = await add_runs(sessionmaker, tmp_path, "sweep", [RunStatus.SUCCEEDED] * 2)
    other = await add_runs(sessionmaker, tmp_path, "other", [RunStatus.SUCCEEDED])
    script_folder = run_folder(tmp_path, "sweep", ids[0]).parent
    for name in ("999", other[0], "notes", "007"):
        (script_folder / str(name) / "output").mkdir(parents=True)

    await apply_retention(sessionmaker, tmp_path, "sweep", 5)

    assert await remaining(sessionmaker, "sweep") == ids
    names = sorted(entry.name for entry in script_folder.iterdir())
    assert names == sorted([*(str(run_id) for run_id in ids), "notes", "007"])
    assert run_folder(tmp_path, "other", other[0]).is_dir()


async def test_a_folder_that_could_not_be_deleted_is_retried(
    tmp_path: Path, sessionmaker: Sessionmaker, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await add_runs(sessionmaker, tmp_path, "retry", [RunStatus.SUCCEEDED] * 2)
    rmtree = shutil.rmtree

    def fail(path: Path) -> None:
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(shutil, "rmtree", fail)
    await apply_retention(sessionmaker, tmp_path, "retry", 1)
    assert run_folder(tmp_path, "retry", ids[0]).is_dir()

    monkeypatch.setattr(shutil, "rmtree", rmtree)
    await apply_retention(sessionmaker, tmp_path, "retry", 1)
    assert not run_folder(tmp_path, "retry", ids[0]).exists()
    assert run_folder(tmp_path, "retry", ids[1]).is_dir()


async def test_scripts_without_a_runs_folder_are_fine(
    tmp_path: Path, sessionmaker: Sessionmaker, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "plain").write_text("")
    with caplog.at_level(logging.WARNING):
        await apply_retention(sessionmaker, tmp_path, "missing", 1)
        await apply_retention(sessionmaker, tmp_path, "plain", 1)
    assert caplog.text == ""
