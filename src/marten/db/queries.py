"""Read-only queries over runs and one-time scheduled runs, shared by the pages."""

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from marten.db.models import Run, ScheduledRun, ScheduledRunStatus

DEFAULT_RECENT_RUNS = 50
"""Runs shown by a run list unless asked for another number."""


async def latest_runs(session: AsyncSession) -> dict[str, Run]:
    """The most recently created run of every script that has runs, by script id."""
    newest = select(func.max(Run.id)).group_by(Run.script_id)
    result = await session.scalars(select(Run).where(Run.id.in_(newest)))
    return {run.script_id: run for run in result}


async def recent_runs(
    session: AsyncSession, *, script_id: str | None = None, limit: int = DEFAULT_RECENT_RUNS
) -> Sequence[Run]:
    """The newest ``limit`` runs, newest first; only those of ``script_id`` when given."""
    query = select(Run).order_by(Run.id.desc()).limit(limit)
    if script_id is not None:
        query = query.where(Run.script_id == script_id)
    return (await session.scalars(query)).all()


async def next_one_time_runs(
    session: AsyncSession, after: datetime, *, script_id: str | None = None
) -> dict[str, datetime]:
    """The earliest pending one-time run after ``after`` of every script that has one.

    Only the run of ``script_id`` is looked up when it is given.
    """
    query = (
        select(ScheduledRun.script_id, func.min(ScheduledRun.run_at))
        .where(ScheduledRun.status == ScheduledRunStatus.PENDING, ScheduledRun.run_at > after)
        .group_by(ScheduledRun.script_id)
    )
    if script_id is not None:
        query = query.where(ScheduledRun.script_id == script_id)
    result = await session.execute(query)
    return {script: run_at for script, run_at in result}
