"""Read-only queries over runs, shared by the pages."""

from collections.abc import Sequence

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from marten.db.models import Run, RunStatus

DEFAULT_RECENT_RUNS = 50
"""Runs shown by a run list unless asked for another number."""


async def latest_runs(session: AsyncSession) -> dict[str, Run]:
    """The most recently created run of every script that has runs, by script id."""
    newest = select(func.max(Run.id)).group_by(Run.script_id)
    result = await session.scalars(select(Run).where(Run.id.in_(newest)))
    return {run.script_id: run for run in result}


async def recent_runs(
    session: AsyncSession,
    *,
    script_id: str | None = None,
    status: RunStatus | None = None,
    before_id: int | None = None,
    limit: int = DEFAULT_RECENT_RUNS,
) -> Sequence[Run]:
    """The newest ``limit`` runs, newest first.

    Only runs of ``script_id``, with ``status`` and with an id below ``before_id`` when
    given; ``before_id`` pages through older runs (keyset pagination by id).
    """
    query = select(Run).order_by(Run.id.desc()).limit(limit)
    if script_id is not None:
        query = query.where(Run.script_id == script_id)
    if status is not None:
        query = query.where(Run.status == status)
    if before_id is not None:
        query = query.where(Run.id < before_id)
    return (await session.scalars(query)).all()


async def run_script_ids(session: AsyncSession) -> list[str]:
    """The ids of every script that has runs, sorted."""
    result = await session.scalars(select(Run.script_id).distinct().order_by(Run.script_id))
    return list(result)
