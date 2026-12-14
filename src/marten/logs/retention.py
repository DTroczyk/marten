"""Deleting old runs of a script: database rows, log files and outputs (spec §3 step 7)."""

import asyncio
import logging
import shutil
from pathlib import Path

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten.db.models import UNFINISHED_STATUSES, Run
from marten.logs.paths import RUNS_FOLDER, run_folder, script_runs_folder

logger = logging.getLogger(__name__)


async def apply_retention(
    sessionmaker: async_sessionmaker[AsyncSession], data_dir: Path, script_id: str, keep_runs: int
) -> None:
    """Keep the newest ``keep_runs`` finished runs of ``script_id``; delete the older ones.

    Newest means most recently ended, so a run that has just ended is kept even when runs
    were skipped while it ran. Skipped runs count like any other finished run; ``running``
    and ``queued`` runs are never deleted. Rows are deleted first, then every run folder of
    the script without a row, which also retries folders an earlier attempt could not delete.
    Errors are logged, never raised: retention must not fail a run.
    """
    try:
        run_ids = await _delete_old_runs(sessionmaker, script_id, keep_runs)
        orphaned = await _orphaned_run_ids(sessionmaker, data_dir, script_id)
    except Exception:
        logger.exception("Deleting old runs of %s failed", script_id)
        return
    for run_id in orphaned:
        await asyncio.to_thread(remove_run_folder, data_dir, script_id, run_id)
    if run_ids:
        logger.info("Deleted %d old run(s) of %s", len(run_ids), script_id)


async def _delete_old_runs(
    sessionmaker: async_sessionmaker[AsyncSession], script_id: str, keep_runs: int
) -> list[int]:
    """Delete the rows of finished runs beyond the newest ``keep_runs``; return their ids."""
    finished = (Run.script_id == script_id, Run.status.not_in(UNFINISHED_STATUSES))
    ended_at = func.coalesce(Run.finished_at, Run.created_at)
    async with sessionmaker() as session:
        result = await session.scalars(
            select(Run.id)
            .where(*finished)
            .order_by(ended_at.desc(), Run.id.desc())
            .offset(keep_runs)
        )
        run_ids = list(result)
        if run_ids:
            await session.execute(delete(Run).where(Run.id.in_(run_ids), *finished))
            await session.commit()
    return run_ids


async def _orphaned_run_ids(
    sessionmaker: async_sessionmaker[AsyncSession], data_dir: Path, script_id: str
) -> list[int]:
    """Ids of the script's run folders that have no row in the database."""
    folder_ids = await asyncio.to_thread(_run_folder_ids, data_dir, script_id)
    if not folder_ids:
        return []
    async with sessionmaker() as session:
        result = await session.scalars(
            select(Run.id).where(Run.script_id == script_id, Run.id.in_(folder_ids))
        )
        known = set(result)
    return sorted(set(folder_ids) - known)


def _run_folder_ids(data_dir: Path, script_id: str) -> list[int]:
    """Run ids named by the subfolders of ``<DATA_DIR>/runs/<script>``; others are ignored."""
    try:
        names = [entry.name for entry in script_runs_folder(data_dir, script_id).iterdir()]
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [
        int(name)
        for name in names
        if name.isascii() and name.isdecimal() and str(int(name)) == name
    ]


def remove_run_folder(data_dir: Path, script_id: str, run_id: int) -> bool:
    """Delete the folder of a run; return whether it is gone. Blocking: use a thread.

    The folder must resolve to exactly ``<DATA_DIR>/runs/<script>/<run>``: a folder reached
    through a symbolic link, or a script id that is not a single path component, is refused
    and logged. Errors are logged, never raised.
    """
    folder = run_folder(data_dir, script_id, run_id)
    runs_root = (data_dir / RUNS_FOLDER).resolve()
    expected = runs_root / script_id / str(run_id)
    if expected.parent.parent != runs_root or folder.resolve() != expected:
        logger.error("Refusing to delete run folder %s: it is outside %s", folder, runs_root)
        return False
    try:
        shutil.rmtree(expected)
    except FileNotFoundError:
        return True
    except OSError:
        logger.warning("Cannot delete run folder %s", folder, exc_info=True)
        return False
    return True
