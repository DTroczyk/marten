"""Starting runs and following them to the end (spec §3).

:class:`RunService` lives on ``app.state.runs``. It checks a run request, records the run,
emits run events and executes the script in a background task, streaming masked output
lines to the run's log file, to its :class:`~marten.runner.output.OutputBroker` and as
``RunOutput`` events. After a run ends, and after a run is skipped, the script's runs
beyond ``keep_runs`` are deleted. Skipped runs never start and get no log file.

Runs of one script never overlap. A request for a script with an unfinished run is recorded
as ``skipped`` (``concurrency: skip``) or waits as ``queued`` until every earlier run of the
script has ended (``concurrency: queue``, first come, first served). Runs of different
scripts run in parallel.

A run that has not ended can be stopped (:meth:`RunService.stop_run`, ADR 0011): a running
run is terminated as on timeout, a queued one leaves the queue without starting; both end
``stopped`` with ``RunStopped``.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import StrEnum
from functools import partial
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten.config import Settings, secret_setting_values
from marten.db.models import UNFINISHED_STATUSES, Run, RunStatus, RunTrigger
from marten.db.types import utcnow
from marten.events.dispatcher import EventDispatcher
from marten.events.model import (
    Event,
    run_failed,
    run_finished,
    run_output,
    run_skipped,
    run_started,
    run_stopped,
    run_timed_out,
)
from marten.logs.live import LiveLog
from marten.logs.outputs import output_folder
from marten.logs.paths import log_path
from marten.logs.retention import apply_retention
from marten.logs.writer import RunLogWriter
from marten.manifest import ManifestRegistry, ScriptEntry, ScriptManifest
from marten.manifest.model import LOCAL_TARGET
from marten.masking import MIN_SECRET_LENGTH, Masker, SecretHold, SecretsInUse
from marten.runner.environment import RunContext, build_environment, check_secret_names
from marten.runner.errors import (
    RunStartError,
    ShuttingDownError,
    UnmaskableSecretsError,
    UnsupportedTargetError,
)
from marten.runner.executor import ExecutionRequest, ExecutionResult, Executor
from marten.runner.hosts import hosts_from_settings
from marten.runner.local import LocalExecutor
from marten.runner.output import OutputBroker, Stream, split_line
from marten.runner.params import ParamValue, resolve_params
from marten.runner.secrets import MissingSecretsError, SecretProvider
from marten.runner.ssh import SshExecutor

CANNOT_START_EXIT_CODE = 127
"""Exit code recorded when the process cannot be started (the shell's "not found"), also
after an unexpected error in the runner."""

INTERNAL_ERROR_LINE = "marten: internal error"
"""The stderr line a run gets after an unexpected error in the runner; the error itself goes
only to the app log (and so to an ``AppError`` event)."""

FINISH_RETRY_DELAY = 1.0
"""Seconds to wait before trying once more to record how a run ended."""

CLOSE_TIMEOUT = 10.0
"""Seconds :meth:`RunService.aclose` waits for ended runs to finish deleting old runs."""

STOPPED_LINE = "marten: stopped from the panel"
"""The stderr line a run's log gets when the owner stops the run (ADR 0011)."""

logger = logging.getLogger(__name__)


class StopResult(StrEnum):
    """What :meth:`RunService.stop_run` did."""

    STOPPING = "stopping"
    """The run is being stopped (also when it already was); it ends shortly, as ``stopped``
    unless it ends on its own first."""
    NOT_ACTIVE = "not_active"
    """No such run is running or queued: it has ended or never existed."""
    SHUTTING_DOWN = "shutting_down"
    """The app is shutting down; the run ends ``interrupted`` like every other active run."""


@dataclass(frozen=True)
class _PreparedRun:
    """A checked run request: everything needed to execute it."""

    entry: ScriptEntry
    manifest: ScriptManifest
    executor: Executor
    params: dict[str, ParamValue]
    secrets: dict[str, str]
    masker: Masker
    secrets_hold: SecretHold
    """Keeps the secret values in the secrets in use until released."""


@dataclass(eq=False)
class _ActiveRun:
    """A run whose task has not finished yet."""

    run_id: int
    script_id: str
    trigger: RunTrigger
    target: str
    masker: Masker
    broker: OutputBroker
    log: RunLogWriter
    ended: asyncio.Future[None]
    """Done once the run has ended; the script's next queued run waits for it."""
    secrets_hold: SecretHold
    """Released once the run has ended."""
    task: asyncio.Task[None] | None = None
    stop_requested: bool = False
    """Set at once by :meth:`RunService.stop_run`; a queued run then never starts."""
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    """Set once the stop line is in the log; tells the executor to stop the process."""


class RunService:
    """Starts runs, tracks them while they execute and records how they end.

    Call :meth:`start` once the database is ready and :meth:`aclose` at shutdown, which
    terminates running processes and marks their runs ``interrupted``. ``executors`` maps
    a ``run.target`` to the executor that runs it; by default ``local`` and every configured
    host (:func:`default_executors`).

    The secret values of every run are added to ``secrets_in_use`` from when they are
    fetched until the run has ended, so the app log and ``AppError`` events are masked with
    them while the run's task can quote them. An exception leaving :meth:`start_run` is
    raised after the values are released, so whatever the caller logs about it is not
    masked with them; none of those exceptions carries a secret value today.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        sessionmaker: async_sessionmaker[AsyncSession],
        registry: ManifestRegistry,
        events: EventDispatcher,
        secrets: SecretProvider,
        inherited_environment: Mapping[str, str],
        executors: Mapping[str, Executor] | None = None,
        secrets_in_use: SecretsInUse | None = None,
    ) -> None:
        self._settings = settings
        self._sessionmaker = sessionmaker
        self._registry = registry
        self._events = events
        self._secrets = secrets
        self._inherited_environment = dict(inherited_environment)
        self._executors = dict(executors) if executors is not None else default_executors(settings)
        self._runs: dict[int, _ActiveRun] = {}
        # Every run's task by run id, including runs that have ended but still delete old runs,
        # and the tasks marking runs interrupted whose start was cancelled.
        self._tasks: dict[int, asyncio.Task[None]] = {}
        # Per script with an unfinished run: done when the script's latest run has ended.
        self._last_run_ended: dict[str, asyncio.Future[None]] = {}
        self._closing = False
        self._secrets_in_use = secrets_in_use if secrets_in_use is not None else SecretsInUse()

    async def start(self) -> None:
        """Mark runs left ``running`` or ``queued`` by a previous app process ``interrupted``."""
        async with self._sessionmaker() as session:
            result = await session.execute(
                update(Run)
                .where(Run.status.in_(UNFINISHED_STATUSES))
                .values(status=RunStatus.INTERRUPTED, finished_at=utcnow())
            )
            await session.commit()
        count = cast(CursorResult[Any], result).rowcount
        if count:
            logger.warning("Marked %d run(s) interrupted by the previous shutdown", count)

    async def aclose(self) -> None:
        """Refuse new runs, mark active runs ``interrupted`` and terminate their processes.

        Queued runs are marked ``interrupted`` too and never start. Runs that have already
        ended get up to :data:`CLOSE_TIMEOUT` seconds to finish deleting old runs and are
        then cancelled, so no run uses the database once this returns.
        """
        self._closing = True
        await self._interrupt_active()
        await self._finish_ended()

    async def _interrupt_active(self) -> None:
        """Mark active and queued runs ``interrupted``, cancel them and wait for them."""
        active = list(self._runs.values())
        if not active:
            return
        logger.warning("Interrupting %d active run(s) for shutdown", len(active))
        await self._update_active(
            [run.run_id for run in active], status=RunStatus.INTERRUPTED, finished_at=utcnow()
        )
        tasks = [run.task for run in active if run.task is not None]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # A task cancelled before its first step never reaches its own cleanup.
        for run in active:
            run.secrets_hold.release()
            await run.log.close()
            run.broker.close()
            self._runs.pop(run.run_id, None)
            self._release(run.script_id, run.ended)

    async def _finish_ended(self) -> None:
        """Wait for the tasks of ended runs (deleting old runs), cancelling them after
        :data:`CLOSE_TIMEOUT` seconds."""
        if not self._tasks:
            return
        _, pending = await asyncio.wait(set(self._tasks.values()), timeout=CLOSE_TIMEOUT)
        if pending:
            logger.warning("Cancelling %d run(s) still deleting old runs", len(pending))
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)

    def output(self, run_id: int) -> OutputBroker | None:
        """The live output of an active run, or ``None`` once it has ended."""
        active = self._runs.get(run_id)
        return active.broker if active is not None else None

    def live_log(self, run_id: int) -> LiveLog | None:
        """The output broker and log writer of an active run, or ``None`` once it has ended.

        While this returns ``None`` for a recorded run, its final status is in the database
        and its log file is complete.
        """
        active = self._runs.get(run_id)
        return LiveLog(active.broker, active.log) if active is not None else None

    async def wait(self, run_id: int) -> None:
        """Wait until the run has ended and its old runs are deleted, or until a run whose start
        was cancelled is marked ``interrupted``; returns at once for runs that are done."""
        task = self._tasks.get(run_id)
        if task is not None:
            await asyncio.wait({task})

    def is_stopping(self, run_id: int) -> bool:
        """Whether a stop was requested for the run and it has not ended yet."""
        active = self._runs.get(run_id)
        return active is not None and active.stop_requested

    async def stop_run(self, run_id: int) -> StopResult:
        """Stop a running run, or take a queued run out of the queue (ADR 0011).

        The run's log gets :data:`STOPPED_LINE`, then a running run's process is terminated
        as on timeout (SIGTERM, SIGKILL after the grace period) and the run is recorded
        ``stopped`` with ``RunStopped``. A queued run never starts: it is recorded ``stopped``
        without ``started_at`` and gets ``RunStopped`` without ``RunStarted``; runs queued
        behind it keep their order and still wait for the run before it.

        Returns without waiting for the run to end (:meth:`wait` does). A run that ends on
        its own meanwhile keeps its real result. A second request for the same run changes
        nothing. During shutdown nothing is stopped: the run ends ``interrupted``. If the stop
        line cannot be written, the error goes to the app log and the run is stopped anyway.
        """
        if self._closing:
            return StopResult.SHUTTING_DOWN
        active = self._runs.get(run_id)
        if active is None:
            return StopResult.NOT_ACTIVE
        if not active.stop_requested:
            active.stop_requested = True
            try:
                await self._on_line(active, "stderr", STOPPED_LINE)
            except Exception:
                # The run is stopped all the same; the caller is not told about the log.
                logger.exception("Cannot write the stop line to the log of run %d", run_id)
            finally:
                active.stop.set()
        return StopResult.STOPPING

    async def display_masker(self, script_id: str) -> Masker | None:
        """A masker for the current secret values of a script, to show stored run data.

        The app's own secret settings are masked too, as in events. Secrets missing from the
        provider have no value to leak and are left out. Returns ``None`` when the values
        cannot all be masked: the script is unknown or its manifest invalid (its secrets are
        not known), the provider fails, or a secret is too short to be masked. Callers then
        hide what they would have shown.
        """
        entry = self._registry.get(script_id)
        if entry is None or entry.manifest is None:
            return None
        names = list(entry.manifest.secrets)
        try:
            try:
                secrets = await self._secrets.get(names)
            except MissingSecretsError as exc:
                available = [name for name in names if name not in exc.names]
                secrets = await self._secrets.get(available)
        except RunStartError:
            return None
        if any(0 < len(value) < MIN_SECRET_LENGTH for value in secrets.values()):
            return None
        return Masker([*secrets.values(), *secret_setting_values(self._settings).values()])

    async def start_run(
        self, script_id: str, trigger: RunTrigger, params: Mapping[str, ParamValue]
    ) -> int:
        """Check the request, record a run and execute it now or once its turn comes.

        When the script has no unfinished run, the run is recorded ``running``,
        ``RunStarted`` is emitted and the script executed. Otherwise the script's
        ``concurrency`` decides: ``skip`` records a ``skipped`` run and emits
        ``RunSkipped``; ``queue`` records a ``queued`` run that starts (and emits
        ``RunStarted``) after the script's earlier runs have ended.

        Returns the run id without waiting for the run to start or end. Raises
        :class:`RunStartError` before anything is recorded when the script is unknown or
        invalid, its target is not supported, a parameter is wrong or a secret is missing.
        """
        self._refuse_if_closing()
        prepared = await self._prepare(script_id, params)
        try:
            return await self._start_prepared(script_id, trigger, prepared)
        except BaseException:
            prepared.secrets_hold.release()
            raise

    async def _start_prepared(
        self, script_id: str, trigger: RunTrigger, prepared: _PreparedRun
    ) -> int:
        """Skip, or record and execute, a checked run request (see :meth:`start_run`).

        The run's task takes over ``prepared.secrets_hold``; a skipped run releases it.
        """
        # aclose() may have run while the request was checked.
        self._refuse_if_closing()
        # Nothing awaits between this check and the reservation below, so two requests
        # cannot both find the script idle.
        previous = self._last_run_ended.get(script_id)
        if previous is not None and prepared.manifest.concurrency == "skip":
            try:
                return await self._skip(script_id, trigger, prepared)
            finally:
                prepared.secrets_hold.release()
        ended: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._last_run_ended[script_id] = ended
        try:
            run = await self._record(script_id, trigger, prepared, queued=previous is not None)
        except BaseException:
            self._release_after(script_id, ended, previous)
            raise
        active = _ActiveRun(
            run_id=run.id,
            script_id=script_id,
            trigger=trigger,
            target=run.target,
            masker=prepared.masker,
            broker=OutputBroker(),
            log=RunLogWriter(log_path(self._settings.data_dir, script_id, run.id)),
            ended=ended,
            secrets_hold=prepared.secrets_hold,
        )
        self._runs[run.id] = active
        if previous is None:
            self._emit(active, run_started)
        active.task = asyncio.create_task(
            self._execute(active, prepared, previous), name=f"run-{run.id}"
        )
        self._tasks[run.id] = active.task
        active.task.add_done_callback(lambda _: self._tasks.pop(run.id, None))
        return run.id

    async def _record(
        self, script_id: str, trigger: RunTrigger, prepared: _PreparedRun, *, queued: bool
    ) -> Run:
        """Insert a ``running`` or ``queued`` run; raises :class:`RunStartError` on shutdown.

        A run that is inserted but not returned, because the shutdown began meanwhile or
        the request was cancelled (e.g. the client disconnected), is marked ``interrupted``
        (:meth:`_interrupt_unstarted`): no task would ever end it.
        """
        now = utcnow()
        run = Run(
            script_id=script_id,
            trigger=trigger,
            target=prepared.manifest.run.target,
            status=RunStatus.QUEUED if queued else RunStatus.RUNNING,
            params=dict(prepared.params),
            created_at=now,
            started_at=None if queued else now,
        )
        committed = False
        try:
            async with self._sessionmaker() as session:
                session.add(run)
                await session.commit()
                committed = True
            if self._closing:
                # aclose() ran while this request awaited; it cannot see this run any more.
                raise ShuttingDownError
        except BaseException as exc:
            # The id is set once the insert has run. A cancelled commit may still have
            # committed the row: aiosqlite runs a queued COMMIT on its worker thread even
            # when the await for it is cancelled. A commit that raised was rolled back.
            if committed or (run.id is not None and not isinstance(exc, Exception)):
                await self._interrupt_unstarted(run)
            raise
        return run

    async def _interrupt_unstarted(self, run: Run) -> None:
        """Mark a recorded run that no task will execute ``interrupted``.

        The update runs in its own task, kept in ``_tasks`` until it is done, and is awaited
        through :func:`asyncio.shield`: the request is usually being cancelled already, and
        a second cancellation must not stop the update half-way. :meth:`aclose` and
        :meth:`wait` wait for the task like for a run's task.
        """
        run_id = run.id
        task = asyncio.create_task(
            self._mark_interrupted(run_id, run.created_at), name=f"interrupt-run-{run_id}"
        )
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))
        await asyncio.shield(task)

    async def _mark_interrupted(self, run_id: int, created_at: datetime) -> None:
        """Mark an unfinished run ``interrupted``; never raises.

        ``created_at`` must match too: should the insert have been rolled back after all,
        SQLite may have given its id to another run, which must not be touched.
        """
        try:
            async with self._sessionmaker() as session:
                await session.execute(
                    update(Run)
                    .where(
                        Run.id == run_id,
                        Run.created_at == created_at,
                        Run.status.in_(UNFINISHED_STATUSES),
                    )
                    .values(status=RunStatus.INTERRUPTED, finished_at=utcnow())
                )
                await session.commit()
        except Exception:
            logger.exception(
                "Cannot mark run %d interrupted; it stays unfinished until the app restarts",
                run_id,
            )

    async def _skip(self, script_id: str, trigger: RunTrigger, prepared: _PreparedRun) -> int:
        """Record a ``skipped`` run, which never starts, and emit ``RunSkipped``."""
        now = utcnow()
        run = Run(
            script_id=script_id,
            trigger=trigger,
            target=prepared.manifest.run.target,
            status=RunStatus.SKIPPED,
            params=dict(prepared.params),
            created_at=now,
            finished_at=now,
        )
        async with self._sessionmaker() as session:
            session.add(run)
            await session.commit()
        self._events.emit(
            run_skipped(script=script_id, run_id=run.id, trigger=trigger, target=run.target)
        )
        # Inline, outside _tasks: safe at shutdown, as the scheduler stops before aclose() and
        # the server has finished its requests by then, so no skip is still in progress.
        await self._apply_retention(script_id, prepared.manifest)
        return run.id

    def _refuse_if_closing(self) -> None:
        """Raise :class:`RunStartError` once the shutdown has begun."""
        if self._closing:
            raise ShuttingDownError

    async def _apply_retention(self, script_id: str, manifest: ScriptManifest) -> None:
        """Delete the script's finished runs beyond its ``keep_runs``; never raises."""
        keep_runs = manifest.effective_keep_runs(self._settings.keep_runs_default)
        await apply_retention(self._sessionmaker, self._settings.data_dir, script_id, keep_runs)

    def _release(self, script_id: str, ended: asyncio.Future[None]) -> None:
        """Mark a run as ended, letting the script's next queued run start."""
        if not ended.done():
            ended.set_result(None)
        if self._last_run_ended.get(script_id) is ended:
            del self._last_run_ended[script_id]

    def _release_after(
        self, script_id: str, ended: asyncio.Future[None], previous: asyncio.Future[None] | None
    ) -> None:
        """Release a run that was not recorded, or was stopped in the queue, once ``previous``
        (the script's earlier run) has ended, so a run queued behind it never overlaps the
        earlier one."""
        if previous is None or previous.done():
            self._release(script_id, ended)
        else:
            previous.add_done_callback(lambda _: self._release(script_id, ended))

    def executor_for(self, target: str) -> Executor:
        """The executor for ``run.target``; raises :class:`RunStartError` if there is none."""
        executor = self._executors.get(target)
        if executor is None:
            raise UnsupportedTargetError(target)
        return executor

    async def _prepare(self, script_id: str, params: Mapping[str, ParamValue]) -> _PreparedRun:
        """Check a run request and fetch its secrets; raises :class:`RunStartError`."""
        entry = self._registry.get(script_id)
        if entry is None:
            msg = f"unknown script {script_id!r}"
            raise RunStartError(msg)
        manifest = entry.manifest
        if manifest is None:
            msg = f"script {script_id!r} has an invalid script.yaml and cannot be run"
            raise RunStartError(msg)
        executor = self.executor_for(manifest.run.target)
        resolved = resolve_params(manifest, params)
        check_secret_names(manifest.secrets)
        secrets, masker, hold = await self._fetch_secrets(manifest)
        return _PreparedRun(entry, manifest, executor, resolved, secrets, masker, hold)

    async def _fetch_secrets(
        self, manifest: ScriptManifest
    ) -> tuple[dict[str, str], Masker, SecretHold]:
        """Fetch the script's secrets, a masker for them and their hold in the secrets in use;
        raises :class:`RunStartError`.

        The caller owns the hold and releases it once the run has ended or is not started.
        """
        secrets = await self._secrets.get(manifest.secrets)
        unmaskable = [n for n in manifest.secrets if 0 < len(secrets[n]) < MIN_SECRET_LENGTH]
        if unmaskable:
            raise UnmaskableSecretsError(unmaskable, MIN_SECRET_LENGTH)
        return secrets, Masker(secrets.values()), self._secrets_in_use.hold(secrets.values())

    async def _refetch_secrets(self, active: _ActiveRun, prepared: _PreparedRun) -> _PreparedRun:
        """Fetch the secrets of a run that waited again, so edits made meanwhile apply."""
        secrets, masker, hold = await self._fetch_secrets(prepared.manifest)
        active.secrets_hold.release()
        active.masker, active.secrets_hold = masker, hold
        return replace(prepared, secrets=secrets, masker=masker, secrets_hold=hold)

    async def _execute(
        self, active: _ActiveRun, prepared: _PreparedRun, previous: asyncio.Future[None] | None
    ) -> None:
        """Wait for ``previous`` (the script's earlier run) to end if given, then run the
        script and record the result; errors end the run, never the app.

        A run that waited reads its secrets again when it starts; a secret missing by then
        fails the run like a process that cannot start, and so does an unexpected error
        (:meth:`_fail_internal`). A run stopped while it waits never starts
        (:meth:`_stop_queued`).
        Once the run has ended, its log is closed and old runs of the script are deleted.
        """
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            try:
                if previous is not None:
                    if not await self._wait_turn(active, previous):
                        await self._record_end(active, partial(self._stop_queued, active))
                        return
                    if not await self._dequeue(active):
                        return
                    started = loop.time()
                result = await self._run(active, prepared, refetch_secrets=previous is not None)
            except Exception:
                logger.exception(
                    "Run %d of %s failed in the runner", active.run_id, active.script_id
                )
                await self._fail_internal(active, round((loop.time() - started) * 1000))
            else:
                duration_ms = round((loop.time() - started) * 1000)
                await self._record_end(active, partial(self._finish, active, result, duration_ms))
        finally:
            try:
                # The log is complete before readers learn that the run has ended.
                await active.log.close()
                active.broker.close()
                self._runs.pop(active.run_id, None)
                # A run stopped in the queue is released only once the run before it has
                # ended, so the runs queued behind it never overlap that one.
                self._release_after(active.script_id, active.ended, previous)
            finally:
                active.secrets_hold.release()
        await self._apply_retention(active.script_id, prepared.manifest)

    async def _wait_turn(self, active: _ActiveRun, previous: asyncio.Future[None]) -> bool:
        """Wait until ``previous`` (the script's earlier run) has ended; return ``False`` if
        the run was stopped first."""
        stopped = asyncio.create_task(active.stop.wait())
        waits: set[asyncio.Future[Any]] = {previous, stopped}
        try:
            # asyncio.wait, unlike awaiting the future, never cancels it.
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            stopped.cancel()
        # Checked here, not through `stopped`: the stop line may still be being written.
        return not active.stop_requested

    async def _run(
        self, active: _ActiveRun, prepared: _PreparedRun, *, refetch_secrets: bool
    ) -> ExecutionResult:
        """Execute the script; a :class:`RunStartError` becomes a ``marten:`` line on stderr
        and :data:`CANNOT_START_EXIT_CODE`."""
        try:
            if refetch_secrets:
                prepared = await self._refetch_secrets(active, prepared)
            request = await self._request(active, prepared)
            return await prepared.executor.run(request, partial(self._on_line, active))
        except RunStartError as exc:
            await self._on_line(active, "stderr", f"marten: {exc}")
            return ExecutionResult(exit_code=CANNOT_START_EXIT_CODE)

    async def _record_end(self, active: _ActiveRun, record: Callable[[], Awaitable[None]]) -> None:
        """Record how the run ended with ``record`` (:meth:`_finish` or :meth:`_stop_queued`),
        trying once more after :data:`FINISH_RETRY_DELAY` seconds if that fails; never raises.

        If the second attempt fails too, the run stays ``running`` or ``queued`` until the
        next start of the app marks it ``interrupted``.
        """
        try:
            await record()
        except Exception:
            logger.warning(
                "Recording the end of run %d failed; retrying", active.run_id, exc_info=True
            )
        else:
            return
        await asyncio.sleep(FINISH_RETRY_DELAY)
        try:
            await record()
        except Exception:
            logger.exception(
                "Cannot record the end of run %d of %s; it stays unfinished until the app restarts",
                active.run_id,
                active.script_id,
            )

    async def _fail_internal(self, active: _ActiveRun, duration_ms: int) -> None:
        """End a run after an unexpected error like one that cannot start; never raises.

        Used only when there is no result: the error came before or from the executor
        (or from starting a queued run). The run log gets :data:`INTERNAL_ERROR_LINE`
        (never the error itself, which may carry secrets), the run is recorded ``failed``
        with :data:`CANNOT_START_EXIT_CODE` and ``RunFailed`` is emitted (see
        :meth:`_record_end`). A queued run whose start cannot be recorded gets ``RunFailed``
        without ``RunStarted``, as it never started.
        """
        try:
            await self._on_line(active, "stderr", INTERNAL_ERROR_LINE)
        except Exception:
            logger.exception("Cannot write the internal error to the log of run %d", active.run_id)
        result = ExecutionResult(exit_code=CANNOT_START_EXIT_CODE)
        await self._record_end(active, partial(self._finish, active, result, duration_ms))

    async def _stop_queued(self, active: _ActiveRun) -> None:
        """Record a queued run that was stopped before it started ``stopped`` and emit
        ``RunStopped`` with ``DurationMs`` 0 (it gets no ``RunStarted``)."""
        updated = await self._update_active(
            [active.run_id], status=RunStatus.STOPPED, finished_at=utcnow()
        )
        if updated:  # else interrupted by the shutdown meanwhile
            self._emit(active, partial(run_stopped, duration_ms=0))

    async def _dequeue(self, active: _ActiveRun) -> bool:
        """Record a queued run ``running`` and emit ``RunStarted``.

        Returns ``False`` when the run has meanwhile been marked ``interrupted``.
        """
        started = await self._update_active(
            [active.run_id], status=RunStatus.RUNNING, started_at=utcnow()
        )
        if started:
            self._emit(active, run_started)
        return started

    async def _request(self, active: _ActiveRun, prepared: _PreparedRun) -> ExecutionRequest:
        """Create the run's output folder and describe what to execute."""
        output_dir: Path | None = None
        if active.target == LOCAL_TARGET:
            output_dir = output_folder(self._settings.data_dir, active.script_id, active.run_id)
            await asyncio.to_thread(output_dir.mkdir, parents=True, exist_ok=True)
        context = RunContext(
            run_id=active.run_id,
            trigger=active.trigger.value,
            params=prepared.params,
            output_dir=output_dir,
        )
        environment = build_environment(
            context,
            inherited=self._inherited_environment,
            timezone=self._settings.tz,
            data_dir=self._settings.data_dir,
            secrets=prepared.secrets,
        )
        return ExecutionRequest(
            script_dir=prepared.entry.path,
            command=prepared.manifest.run.command,
            environment=environment,
            timeout=prepared.manifest.timeout.total_seconds(),
            stop=active.stop,
        )

    async def _on_line(self, active: _ActiveRun, stream: Stream, text: str) -> None:
        """Mask a whole line, then hand its display pieces to the log file, to subscribers
        and as events.

        Masking comes before :func:`split_line`, so a secret crossing a piece boundary is
        still masked.
        """
        for piece in split_line(active.masker.mask(text)):
            line = active.broker.publish(stream, piece, utcnow())
            await active.log.write(line)
            self._events.emit(
                run_output(
                    script=active.script_id,
                    run_id=active.run_id,
                    trigger=active.trigger,
                    target=active.target,
                    line=piece,
                    stream=stream,
                    timestamp=line.timestamp,
                )
            )

    async def _finish(self, active: _ActiveRun, result: ExecutionResult, duration_ms: int) -> None:
        """Record how the run ended and emit the matching event."""
        if result.stopped:
            status = RunStatus.STOPPED
        elif result.timed_out:
            status = RunStatus.TIMED_OUT
        elif result.exit_code == 0:
            status = RunStatus.SUCCEEDED
        else:
            status = RunStatus.FAILED
        updated = await self._update_active(
            [active.run_id],
            status=status,
            finished_at=utcnow(),
            exit_code=result.exit_code,
            duration_ms=duration_ms,
        )
        if not updated:  # interrupted by the shutdown meanwhile
            return
        if status is RunStatus.STOPPED:
            self._emit(active, partial(run_stopped, duration_ms=duration_ms))
        elif status is RunStatus.TIMED_OUT:
            self._emit(active, partial(run_timed_out, duration_ms=duration_ms))
        elif status is RunStatus.SUCCEEDED:
            self._emit(active, partial(run_finished, duration_ms=duration_ms))
        else:
            failed = partial(run_failed, exit_code=result.exit_code, duration_ms=duration_ms)
            self._emit(active, failed)

    def _emit(self, active: _ActiveRun, factory: Callable[..., Event]) -> None:
        """Emit the event ``factory`` builds from the run's common properties."""
        event = factory(
            script=active.script_id,
            run_id=active.run_id,
            trigger=active.trigger,
            target=active.target,
        )
        self._events.emit(event)

    async def _update_active(self, run_ids: Collection[int], **values: object) -> bool:
        """Update runs that are still ``running`` or ``queued``; return whether any row changed.

        The status condition makes the first final status win, e.g. ``interrupted`` set by
        the shutdown over a result that arrives just after it.
        """
        async with self._sessionmaker() as session:
            result = await session.execute(
                update(Run)
                .where(Run.id.in_(run_ids), Run.status.in_(UNFINISHED_STATUSES))
                .values(**values)
            )
            await session.commit()
        return bool(cast(CursorResult[Any], result).rowcount)


def default_executors(settings: Settings) -> dict[str, Executor]:
    """``local`` and an :class:`SshExecutor` for every configured host, by target name."""
    executors: dict[str, Executor] = {LOCAL_TARGET: LocalExecutor()}
    for name, host in hosts_from_settings(settings).items():
        executors[name] = SshExecutor(host)
    return executors
