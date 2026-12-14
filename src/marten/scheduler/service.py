"""The scheduler: starts cron and one-time runs when they are due (spec §3, "Scheduling").

:class:`Scheduler` lives on ``app.state.scheduler``. Cron schedules come from the manifests
and follow every reload of the registry; one-time runs are rows of ``scheduled_runs``. Due
runs are requested from the run service, so the script's concurrency policy applies.

The loop sleeps until the earliest due time, at most :data:`MAX_SLEEP` so that wall
clock changes are noticed, and wakes early when schedules change. Each wake re-reads the
clock. Runs missed while the app was down are not caught up, and a run the loop reaches
more than :data:`MISFIRE_GRACE` late (e.g. after the host was suspended) is not started;
every cron time within the grace still fires once. When the wall clock jumps backwards,
nothing fires until it reaches the next time computed before the jump again, as with cron
daemons.
"""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final, Protocol, cast
from zoneinfo import ZoneInfo

from sqlalchemy import CursorResult, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten.db.models import RunTrigger, ScheduledRun, ScheduledRunStatus
from marten.db.types import utcnow
from marten.manifest import ManifestRegistry
from marten.runner.errors import RunStartError
from marten.runner.params import ParamValue, resolve_params
from marten.scheduler.cron import next_fire_time

MAX_SLEEP = timedelta(minutes=1)
"""Longest sleep, so a changed wall clock is noticed within a minute."""

MISFIRE_GRACE = timedelta(minutes=1)
"""How late a due run may still start; later ones are skipped, never caught up."""

RETRY_DELAY = timedelta(seconds=1)
"""How long to wait after a scheduler pass failed unexpectedly."""

STOP_TIMEOUT = 10.0
"""Seconds :meth:`Scheduler.stop` waits for the current pass before cancelling it."""

MAX_MISSED_COUNT = 1000
"""Missed cron times counted one by one for the log; beyond this the count is a lower bound."""

MISSED_REASON = "Marten was not running at the scheduled time"
"""Reason recorded for one-time runs that fell due while the app was down."""

LATE_REASON = "the scheduler could not start the run on time"
"""Reason recorded for one-time runs reached more than :data:`MISFIRE_GRACE` late."""

INTERNAL_ERROR_REASON = "internal error; see the app log"
"""Reason recorded when starting a one-time run failed unexpectedly."""

logger = logging.getLogger(__name__)


class ScheduleErrorKind(StrEnum):
    """Why a one-time run cannot be scheduled; the web layer words each in the UI language."""

    NAIVE_TIME = "naive_time"
    PAST_TIME = "past_time"
    UNKNOWN_SCRIPT = "unknown_script"
    INVALID_MANIFEST = "invalid_manifest"


_SCHEDULE_ERROR_MESSAGES: Final = MappingProxyType(
    {
        ScheduleErrorKind.NAIVE_TIME: "the run time must include a time zone",
        ScheduleErrorKind.PAST_TIME: "the run time must be in the future",
        ScheduleErrorKind.UNKNOWN_SCRIPT: "unknown script",
        ScheduleErrorKind.INVALID_MANIFEST: "the script has an invalid script.yaml",
    }
)


class ScheduleError(Exception):
    """A one-time run cannot be scheduled; ``kind`` says why (the message is English)."""

    def __init__(self, kind: ScheduleErrorKind, script_id: str) -> None:
        self.kind = kind
        self.script_id = script_id
        super().__init__(f"{_SCHEDULE_ERROR_MESSAGES[kind]}: {script_id}")


class Clock(Protocol):
    """The time source of the scheduler, replaceable in tests."""

    def now(self) -> datetime:
        """The current time, timezone-aware."""
        ...

    async def sleep_until(self, when: datetime) -> None:
        """Return once ``now()`` has reached ``when`` (at once if it has already)."""
        ...


class SystemClock:
    """The real clock: :func:`~marten.db.types.utcnow` and :func:`asyncio.sleep`."""

    def now(self) -> datetime:
        """The current time in UTC."""
        return utcnow()

    async def sleep_until(self, when: datetime) -> None:
        """Sleep until ``when``; a wall clock change during the sleep is not followed."""
        await asyncio.sleep(max(0.0, (when - self.now()).total_seconds()))


class RunStarter(Protocol):
    """What the scheduler needs from :class:`~marten.runner.service.RunService`."""

    async def start_run(
        self, script_id: str, trigger: RunTrigger, params: Mapping[str, ParamValue]
    ) -> int:
        """Start a run; raises :class:`RunStartError` when the request is refused."""
        ...


@dataclass(frozen=True)
class _CronSchedule:
    expression: str
    next_at: datetime | None


@dataclass(frozen=True)
class _PendingRun:
    id: int
    script_id: str
    run_at: datetime
    params: dict[str, ParamValue]


def _pending(row: ScheduledRun) -> _PendingRun:
    params = cast(dict[str, ParamValue], dict(row.params))
    return _PendingRun(row.id, row.script_id, row.run_at, params)


class Scheduler:
    """Starts cron and one-time runs when they are due.

    Call :meth:`start` after the registry has loaded and the run service has started, and
    :meth:`stop` before the run service closes.

    A one-time run stays ``pending`` in the database until its run has started, and is then
    recorded ``started`` together with its run id in one update. While it is being started
    it cannot be cancelled. If the app dies in between, the row is still ``pending`` and is
    marked skipped as missed at the next start; the run itself is marked ``interrupted`` by
    the run service.
    """

    def __init__(
        self,
        *,
        sessionmaker: async_sessionmaker[AsyncSession],
        registry: ManifestRegistry,
        runs: RunStarter,
        timezone: ZoneInfo,
        clock: Clock | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._registry = registry
        self._runs = runs
        self._timezone = timezone
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._cron: dict[str, _CronSchedule] = {}
        self._pending: dict[int, _PendingRun] = {}
        # One-time runs taken out of ``_pending`` by the current pass and not yet recorded.
        self._firing: set[int] = set()
        self._wake = asyncio.Event()
        self._stopping = False
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Load the schedules (see :meth:`load`) and start the loop."""
        await self.load()
        self._task = asyncio.create_task(self._loop(), name="scheduler")

    async def load(self) -> None:
        """Skip one-time runs missed while the app was down, load pending ones and the cron
        schedules, and follow manifest reloads until :meth:`stop`.

        :meth:`start` calls it; on its own it lets :meth:`fire_due` be driven without the
        loop. Calling it again reloads everything.
        """
        now = self._clock.now()
        async with self._sessionmaker() as session:
            result = await session.execute(
                update(ScheduledRun)
                .where(
                    ScheduledRun.status == ScheduledRunStatus.PENDING,
                    ScheduledRun.run_at < now,
                )
                .values(status=ScheduledRunStatus.SKIPPED, reason=MISSED_REASON)
            )
            await session.commit()
            rows = await session.scalars(
                select(ScheduledRun).where(ScheduledRun.status == ScheduledRunStatus.PENDING)
            )
            self._pending = {row.id: _pending(row) for row in rows}
        count = cast(CursorResult[Any], result).rowcount
        if count:
            logger.warning("Skipped %d one-time run(s) missed while the app was down", count)
        self._refresh_cron()
        self._registry.unsubscribe(self._on_reload)
        self._registry.subscribe(self._on_reload)

    async def stop(self) -> None:
        """Let the current pass finish, then stop; no run is started afterwards."""
        self._stopping = True
        self._registry.unsubscribe(self._on_reload)
        self._wake.set()
        if self._task is None:
            return
        try:
            await asyncio.wait_for(self._task, STOP_TIMEOUT)
        except TimeoutError:
            logger.warning("The scheduler did not stop in time and was cancelled")
        self._task = None

    def next_run(self, script_id: str) -> datetime | None:
        """When the script runs next on its own (cron or one-time), in UTC, or ``None``."""
        times = [run.run_at for run in self._pending.values() if run.script_id == script_id]
        schedule = self._cron.get(script_id)
        if schedule is not None and schedule.next_at is not None:
            times.append(schedule.next_at)
        return min(times, default=None)

    async def create_one_time_run(
        self, script_id: str, run_at: datetime, params: Mapping[str, ParamValue]
    ) -> ScheduledRun:
        """Schedule one run of the script at ``run_at`` (timezone-aware) with ``params``.

        The parameters are checked now and again when the run starts, against the
        manifest of that moment. Raises :class:`ScheduleError` for a naive or past
        ``run_at`` and an unknown or invalid script, and
        :class:`~marten.runner.params.InvalidParamsError` for wrong parameters.
        """
        if run_at.tzinfo is None or run_at.utcoffset() is None:
            raise ScheduleError(ScheduleErrorKind.NAIVE_TIME, script_id)
        if run_at <= self._clock.now():
            raise ScheduleError(ScheduleErrorKind.PAST_TIME, script_id)
        entry = self._registry.get(script_id)
        if entry is None:
            raise ScheduleError(ScheduleErrorKind.UNKNOWN_SCRIPT, script_id)
        if entry.manifest is None:
            raise ScheduleError(ScheduleErrorKind.INVALID_MANIFEST, script_id)
        resolve_params(entry.manifest, params)
        row = ScheduledRun(
            script_id=script_id,
            run_at=run_at.astimezone(UTC),
            params=dict(params),
            status=ScheduledRunStatus.PENDING,
        )
        async with self._sessionmaker() as session:
            session.add(row)
            await session.commit()
        self._pending[row.id] = _pending(row)
        self._wake.set()
        return row

    async def cancel_one_time_run(self, script_id: str, scheduled_run_id: int) -> bool:
        """Cancel a pending one-time run of the script; return ``False`` if it is no longer
        pending or belongs to another script.

        A run that is being started at this moment cannot be cancelled any more.
        """
        if scheduled_run_id in self._firing:
            return False
        pending = self._pending.get(scheduled_run_id)
        if pending is not None and pending.script_id != script_id:
            return False
        self._pending.pop(scheduled_run_id, None)
        self._wake.set()
        return await self._finish_pending(
            scheduled_run_id, of_script=script_id, status=ScheduledRunStatus.CANCELLED
        )

    async def pending_one_time_runs(self, script_id: str | None = None) -> Sequence[ScheduledRun]:
        """Pending one-time runs, of one script or all, earliest first."""
        query = select(ScheduledRun).where(ScheduledRun.status == ScheduledRunStatus.PENDING)
        if script_id is not None:
            query = query.where(ScheduledRun.script_id == script_id)
        async with self._sessionmaker() as session:
            rows = await session.scalars(query.order_by(ScheduledRun.run_at, ScheduledRun.id))
            return rows.all()

    async def skipped_one_time_runs(self, script_id: str, limit: int) -> Sequence[ScheduledRun]:
        """The ``limit`` latest skipped one-time runs of the script, latest first."""
        query = (
            select(ScheduledRun)
            .where(
                ScheduledRun.script_id == script_id,
                ScheduledRun.status == ScheduledRunStatus.SKIPPED,
            )
            .order_by(ScheduledRun.run_at.desc(), ScheduledRun.id.desc())
            .limit(limit)
        )
        async with self._sessionmaker() as session:
            return (await session.scalars(query)).all()

    async def fire_due(self) -> bool:
        """Start every cron and one-time run due now; errors are logged per run.

        Returns ``False`` when starting a run failed unexpectedly, so the loop can wait
        before trying again.
        """
        now = self._clock.now()
        ok = True
        for script_id in list(self._cron):
            ok = await self._fire_cron(script_id, now) and ok
        due = sorted(
            (run for run in self._pending.values() if run.run_at <= now),
            key=lambda run: (run.run_at, run.id),
        )
        for run in due:
            ok = await self._fire_once(run, now) and ok
        return ok

    def _advance_cron(self, script_id: str, now: datetime) -> datetime | None:
        """Move the script's schedule past the cron time due now and return that time.

        Returns ``None`` when nothing is due. Times more than :data:`MISFIRE_GRACE` ago are
        skipped with one warning; of the others, the earliest is returned and the next one
        becomes due, so each fires in its own pass.
        """
        # Read and written without awaiting, so a reload in between cannot be overwritten.
        schedule = self._cron.get(script_id)
        if schedule is None or schedule.next_at is None or schedule.next_at > now:
            return None
        expression = schedule.expression
        due: datetime | None = schedule.next_at
        missed = 0
        while due is not None and now - due > MISFIRE_GRACE and missed < MAX_MISSED_COUNT:
            missed += 1
            due = self._next_cron(script_id, expression, due)
        if due is not None and now - due > MISFIRE_GRACE:
            due = self._next_cron(script_id, expression, now - MISFIRE_GRACE)
        if missed:
            more = "+" if missed >= MAX_MISSED_COUNT else ""
            logger.warning(
                "%d%s cron run(s) of %s from %s missed: the scheduler was late",
                missed,
                more,
                script_id,
                schedule.next_at,
            )
        if due is None or due > now:
            self._cron[script_id] = _CronSchedule(expression, due)
            return None
        self._cron[script_id] = _CronSchedule(
            expression, self._next_cron(script_id, expression, due)
        )
        return due

    async def _fire_cron(self, script_id: str, now: datetime) -> bool:
        """Start the script's cron run if one is due; return ``False`` on unexpected errors."""
        if self._advance_cron(script_id, now) is None:
            return True
        try:
            await self._runs.start_run(script_id, RunTrigger.CRON, {})
        except RunStartError as exc:
            logger.warning("Cron run of %s not started: %s", script_id, exc)
        except Exception:
            logger.exception("Starting the cron run of %s failed", script_id)
            return False
        return True

    async def _fire_once(self, run: _PendingRun, now: datetime) -> bool:
        """Start (or skip, if too late) a due one-time run; ``False`` on unexpected errors."""
        # Taken out of ``_pending`` without awaiting, so a cancel sees it either there or
        # in ``_firing``.
        if self._pending.pop(run.id, None) is None:
            return True  # cancelled meanwhile
        self._firing.add(run.id)
        try:
            return await self._start_once(run, now)
        except Exception:
            # Nothing has started: try again in a later pass (the grace still applies).
            logger.exception("Starting one-time run %d of %s failed", run.id, run.script_id)
            self._pending[run.id] = run
            return False
        finally:
            self._firing.discard(run.id)

    async def _start_once(self, run: _PendingRun, now: datetime) -> bool:
        """Request the run and record the outcome; raises only before a run was requested
        or when recording a refusal fails.
        """
        if now - run.run_at > MISFIRE_GRACE:
            await self._skip_once(run, LATE_REASON)
            return True
        try:
            run_id = await self._runs.start_run(run.script_id, RunTrigger.ONCE, run.params)
        except RunStartError as exc:
            await self._skip_once(run, str(exc))
            return True
        except Exception:
            logger.exception("Starting one-time run %d of %s failed", run.id, run.script_id)
            await self._skip_after_error(run)
            return False
        try:
            await self._finish_pending(run.id, status=ScheduledRunStatus.STARTED, run_id=run_id)
        except Exception:
            # The run has started; the row stays pending and is skipped as missed at the
            # next start.
            logger.exception("Recording one-time run %d as started (run %d) failed", run.id, run_id)
            return False
        return True

    async def _skip_once(self, run: _PendingRun, reason: str) -> None:
        """Record a pending one-time run ``skipped`` with ``reason`` and log it."""
        if await self._finish_pending(run.id, status=ScheduledRunStatus.SKIPPED, reason=reason):
            logger.warning("One-time run %d of %s skipped: %s", run.id, run.script_id, reason)

    async def _skip_after_error(self, run: _PendingRun) -> None:
        """Record a one-time run whose start failed unexpectedly; errors are only logged."""
        try:
            await self._finish_pending(
                run.id, status=ScheduledRunStatus.SKIPPED, reason=INTERNAL_ERROR_REASON
            )
        except Exception:
            logger.exception("Recording one-time run %d as skipped failed", run.id)

    async def _finish_pending(
        self, scheduled_run_id: int, *, of_script: str | None = None, **values: object
    ) -> bool:
        """Update a one-time run that is still pending (and of ``of_script`` if given);
        return whether it was."""
        query = update(ScheduledRun).where(
            ScheduledRun.id == scheduled_run_id,
            ScheduledRun.status == ScheduledRunStatus.PENDING,
        )
        if of_script is not None:
            query = query.where(ScheduledRun.script_id == of_script)
        async with self._sessionmaker() as session:
            result = await session.execute(query.values(**values))
            await session.commit()
        return bool(cast(CursorResult[Any], result).rowcount)

    async def _on_reload(self) -> None:
        if not self._stopping:
            self._refresh_cron()

    def _refresh_cron(self) -> None:
        """Take cron schedules from the valid manifests; unchanged ones keep their next time."""
        now = self._clock.now()
        schedules: dict[str, _CronSchedule] = {}
        for entry in self._registry.entries:
            expression = entry.manifest.schedule.cron if entry.manifest is not None else None
            if expression is None:
                continue
            current = self._cron.get(entry.id)
            if current is not None and current.expression == expression:
                schedules[entry.id] = current
            else:
                next_at = self._next_cron(entry.id, expression, now)
                schedules[entry.id] = _CronSchedule(expression, next_at)
        self._cron = schedules
        self._wake.set()

    def _next_cron(self, script_id: str, expression: str, after: datetime) -> datetime | None:
        try:
            return next_fire_time(expression, self._timezone, after)
        except Exception:
            logger.exception("Cannot evaluate the cron expression of %s", script_id)
            return None

    def _next_deadline(self) -> datetime | None:
        times = [run.run_at for run in self._pending.values()]
        times.extend(s.next_at for s in self._cron.values() if s.next_at is not None)
        return min(times, default=None)

    async def _loop(self) -> None:
        while not self._stopping:
            self._wake.clear()
            try:
                ok = await self.fire_due()
                wake_at = self._wake_at()
            except Exception:
                logger.exception("Scheduler pass failed")
                ok = False
                wake_at = self._clock.now()
            if not ok:
                wake_at = max(wake_at, self._clock.now() + RETRY_DELAY)
            if not self._stopping:
                await self._sleep_until(wake_at)

    def _wake_at(self) -> datetime:
        """The earliest due time, but no later than :data:`MAX_SLEEP` from now."""
        latest = self._clock.now() + MAX_SLEEP
        deadline = self._next_deadline()
        return latest if deadline is None else min(deadline, latest)

    async def _sleep_until(self, when: datetime) -> None:
        """Sleep until ``when`` or until woken."""
        sleeper = asyncio.create_task(self._clock.sleep_until(when))
        waker = asyncio.create_task(self._wake.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            sleeper.cancel()
            waker.cancel()
            await asyncio.gather(sleeper, waker, return_exceptions=True)
