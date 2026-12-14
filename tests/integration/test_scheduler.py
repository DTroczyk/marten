"""Tests for the scheduler: cron and one-time runs, reloads, missed runs and the loop."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten.config import load_settings
from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.db.models import Run, RunStatus, RunTrigger, ScheduledRun, ScheduledRunStatus
from marten.manifest import ManifestRegistry
from marten.runner.errors import RunStartError
from marten.runner.params import InvalidParamsError, ParamError, ParamErrorCode, ParamValue
from marten.runner.secrets import SecretsEnvProvider
from marten.runner.service import RunService
from marten.scheduler.service import (
    LATE_REASON,
    MISSED_REASON,
    ScheduleError,
    ScheduleErrorKind,
    Scheduler,
)
from tests.event_fakes import RecordingDispatcher

WARSAW = ZoneInfo("Europe/Warsaw")
START = datetime(2026, 7, 1, 10, 0, 30, tzinfo=UTC)  # 12:00:30 in Warsaw


class FakeClock:
    """A clock that moves only when the test advances it."""

    def __init__(self, now: datetime) -> None:
        self._now = now
        self._changed = asyncio.Condition()
        self.sleeps: list[datetime] = []
        self.slept = asyncio.Event()

    def now(self) -> datetime:
        return self._now

    async def sleep_until(self, when: datetime) -> None:
        self.sleeps.append(when)
        self.slept.set()
        target = when
        async with self._changed:
            await self._changed.wait_for(lambda: self._now >= target)

    def set(self, now: datetime) -> None:
        """Move the clock without waking sleepers, for tests that call ``fire_due``."""
        self._now = now

    async def advance(self, delta: timedelta) -> None:
        async with self._changed:
            self._now += delta
            self._changed.notify_all()


@dataclass
class StartedRun:
    script_id: str
    trigger: RunTrigger
    params: dict[str, ParamValue]


@dataclass
class FakeRuns:
    """Records run requests as runs; can refuse or fail them for chosen scripts."""

    sessionmaker: async_sessionmaker[AsyncSession]
    started: list[StartedRun] = field(default_factory=list)
    refuse: dict[str, str] = field(default_factory=dict)
    crash: set[str] = field(default_factory=set)
    cancel: set[str] = field(default_factory=set)
    on_start: Callable[[str], Awaitable[None]] | None = None
    arrived: asyncio.Event = field(default_factory=asyncio.Event)

    async def start_run(
        self, script_id: str, trigger: RunTrigger, params: Mapping[str, ParamValue]
    ) -> int:
        self.arrived.set()
        if self.on_start is not None:
            await self.on_start(script_id)
        if script_id in self.cancel:
            raise asyncio.CancelledError
        if script_id in self.refuse:
            raise RunStartError(self.refuse[script_id])
        if script_id in self.crash:
            msg = "runner bug"
            raise RuntimeError(msg)
        self.started.append(StartedRun(script_id, trigger, dict(params)))
        run = Run(
            script_id=script_id,
            trigger=trigger,
            target="local",
            status=RunStatus.RUNNING,
            params=dict(params),
        )
        async with self.sessionmaker() as session:
            session.add(run)
            await session.commit()
        return run.id

    async def wait_started(self, count: int) -> None:
        """Wait until ``count`` runs have been started."""
        async with asyncio.timeout(5):
            while len(self.started) < count:
                self.arrived.clear()
                await self.arrived.wait()


@dataclass
class Harness:
    clock: FakeClock
    runs: FakeRuns
    registry: ManifestRegistry
    sessionmaker: async_sessionmaker[AsyncSession]
    scripts_dir: Path
    schedulers: list[Scheduler] = field(default_factory=list)

    def write_script(self, script_id: str, cron: str | None = None, **manifest: Any) -> None:
        folder = self.scripts_dir / script_id
        folder.mkdir(exist_ok=True)
        (folder / "run.sh").write_text("echo hi\n")
        data = {"name": script_id, "run": {"target": "local", "command": "run.sh"}, **manifest}
        if cron is not None:
            data["schedule"] = {"cron": cron}
        (folder / "script.yaml").write_text(yaml.safe_dump(data))

    async def scheduler(self, *, loop: bool = False) -> Scheduler:
        """A loaded scheduler; with ``loop`` its background loop runs too."""
        scheduler = Scheduler(
            sessionmaker=self.sessionmaker,
            registry=self.registry,
            runs=self.runs,
            timezone=WARSAW,
            clock=self.clock,
        )
        await (scheduler.start() if loop else scheduler.load())
        self.schedulers.append(scheduler)
        return scheduler

    async def row(self, scheduled_run_id: int) -> ScheduledRun:
        async with self.sessionmaker() as session:
            row = await session.get(ScheduledRun, scheduled_run_id)
        assert row is not None
        return row


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
    scripts_dir = tmp_path / "scripts"
    data_dir = tmp_path / "data"
    scripts_dir.mkdir()
    data_dir.mkdir()
    await asyncio.to_thread(upgrade_database, data_dir)
    engine = create_engine(database_url(data_dir))
    registry = ManifestRegistry(scripts_dir, set())
    sessionmaker = create_sessionmaker(engine)
    harness = Harness(FakeClock(START), FakeRuns(sessionmaker), registry, sessionmaker, scripts_dir)
    yield harness
    for scheduler in harness.schedulers:
        await scheduler.stop()
    await engine.dispose()


async def at(harness: Harness, scheduler: Scheduler, when: datetime) -> None:
    """Set the clock to ``when`` and let the scheduler start what is due."""
    harness.clock.set(when)
    await scheduler.fire_due()


def warsaw(hour: int, minute: int, second: int = 0, day: int = 1) -> datetime:
    return datetime(2026, 7, day, hour, minute, second, tzinfo=WARSAW)


# Cron schedules


async def test_cron_run_starts_when_due_with_the_cron_trigger(harness: Harness) -> None:
    harness.write_script("tick", "*/5 * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    assert scheduler.next_run("tick") == warsaw(12, 5)
    await at(harness, scheduler, warsaw(12, 4, 59))
    assert harness.runs.started == []
    await at(harness, scheduler, warsaw(12, 5))
    assert harness.runs.started == [StartedRun("tick", RunTrigger.CRON, {})]
    assert scheduler.next_run("tick") == warsaw(12, 10)


async def test_cron_is_evaluated_in_the_configured_time_zone(harness: Harness) -> None:
    harness.write_script("daily", "0 14 * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    assert scheduler.next_run("daily") == datetime(2026, 7, 1, 12, 0, tzinfo=UTC)


async def test_cron_runs_missed_while_the_app_was_down_are_not_caught_up(
    harness: Harness,
) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    # The schedule is computed from the start, so earlier minutes never fire.
    scheduler = await harness.scheduler()
    await scheduler.fire_due()
    assert harness.runs.started == []
    assert scheduler.next_run("tick") == warsaw(12, 1)


async def test_cron_times_reached_too_late_are_skipped_and_the_one_within_grace_fires(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    # As if the host had been suspended for ten minutes: 12:01 to 12:09 are more than a
    # minute late and are skipped with one warning; 12:10 is within the grace and fires.
    await at(harness, scheduler, warsaw(12, 10, 30))
    assert len(harness.runs.started) == 1
    assert "9 cron run(s) of tick from 2026-07-01 10:01:00+00:00 missed" in caplog.text
    assert scheduler.next_run("tick") == warsaw(12, 11)
    await scheduler.fire_due()
    assert len(harness.runs.started) == 1
    await at(harness, scheduler, warsaw(12, 11))
    assert len(harness.runs.started) == 2


async def test_cron_run_slightly_late_still_starts(harness: Harness) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    await at(harness, scheduler, warsaw(12, 1, 45))
    assert len(harness.runs.started) == 1
    assert scheduler.next_run("tick") == warsaw(12, 2)


async def test_scripts_without_a_valid_schedule_have_no_next_run(harness: Harness) -> None:
    harness.write_script("manual")
    harness.write_script("broken", "* * * * *", timeout="never")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    assert scheduler.next_run("manual") is None
    assert scheduler.next_run("broken") is None
    assert scheduler.next_run("missing") is None


async def test_refused_or_failing_cron_run_does_not_stop_other_scripts(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    for script_id in ("a-refused", "b-crashing", "c-fine"):
        harness.write_script(script_id, "* * * * *")
    await harness.registry.reload()
    harness.runs.refuse["a-refused"] = "parameter 'x' is required"
    harness.runs.crash.add("b-crashing")
    scheduler = await harness.scheduler()
    with caplog.at_level(logging.WARNING):
        await at(harness, scheduler, warsaw(12, 1))
    assert [run.script_id for run in harness.runs.started] == ["c-fine"]
    assert "Cron run of a-refused not started: parameter 'x' is required" in caplog.text
    assert "Starting the cron run of b-crashing failed" in caplog.text
    assert scheduler.next_run("a-refused") == warsaw(12, 2)
    assert scheduler.next_run("b-crashing") == warsaw(12, 2)


async def test_manifest_changes_update_schedules_without_restart(harness: Harness) -> None:
    harness.write_script("changed", "0 * * * *")
    harness.write_script("kept", "*/10 * * * *")
    harness.write_script("unscheduled", "* * * * *")
    harness.write_script("removed", "* * * * *")
    harness.write_script("invalid", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    assert scheduler.next_run("changed") == warsaw(13, 0)
    harness.write_script("changed", "30 * * * *")
    harness.write_script("unscheduled")
    harness.write_script("invalid", "* * * * *", timeout="never")
    harness.write_script("added", "45 * * * *")
    (harness.scripts_dir / "removed" / "script.yaml").unlink()
    harness.clock.set(warsaw(12, 0, 40))
    await harness.registry.reload()
    assert scheduler.next_run("changed") == warsaw(12, 30)
    assert scheduler.next_run("kept") == warsaw(12, 10)
    assert scheduler.next_run("added") == warsaw(12, 45)
    for script_id in ("unscheduled", "removed", "invalid"):
        assert scheduler.next_run(script_id) is None


async def test_reload_after_stop_changes_nothing(harness: Harness) -> None:
    harness.write_script("tick", "0 * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    await scheduler.stop()
    harness.write_script("tick", "30 * * * *")
    await harness.registry.reload()
    assert scheduler.next_run("tick") == warsaw(13, 0)


# One-time runs


async def test_one_time_run_starts_at_its_time_with_its_parameters(harness: Harness) -> None:
    params = [{"name": "count", "label": "Count", "type": "number", "required": True}]
    harness.write_script("report", params=params)
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("report", warsaw(13, 0), {"count": 3})
    assert row.run_at == datetime(2026, 7, 1, 11, 0, tzinfo=UTC)
    assert row.status is ScheduledRunStatus.PENDING
    assert [r.id for r in await scheduler.pending_one_time_runs("report")] == [row.id]
    assert scheduler.next_run("report") == warsaw(13, 0)
    await at(harness, scheduler, warsaw(12, 59, 59))
    assert harness.runs.started == []
    await at(harness, scheduler, warsaw(13, 0))
    assert harness.runs.started == [StartedRun("report", RunTrigger.ONCE, {"count": 3})]
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.STARTED
    assert stored.run_id == 1
    assert await scheduler.pending_one_time_runs() == []
    assert scheduler.next_run("report") is None


async def test_next_run_is_the_earlier_of_cron_and_one_time_runs(harness: Harness) -> None:
    harness.write_script("both", "0 13 * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    assert scheduler.next_run("both") == warsaw(13, 0)
    await scheduler.create_one_time_run("both", warsaw(12, 30), {})
    assert scheduler.next_run("both") == warsaw(12, 30)
    later = await scheduler.create_one_time_run("both", warsaw(14, 0), {})
    pending = await scheduler.pending_one_time_runs("both")
    assert [r.run_at for r in pending] == [warsaw(12, 30), warsaw(14, 0)]
    assert pending[-1].id == later.id


@pytest.mark.parametrize(
    ("script_id", "run_at", "kind"),
    [
        ("job", datetime(2026, 7, 1, 13, 0), ScheduleErrorKind.NAIVE_TIME),
        ("job", START, ScheduleErrorKind.PAST_TIME),
        ("job", START - timedelta(minutes=1), ScheduleErrorKind.PAST_TIME),
        ("ghost", START + timedelta(hours=1), ScheduleErrorKind.UNKNOWN_SCRIPT),
        ("broken", START + timedelta(hours=1), ScheduleErrorKind.INVALID_MANIFEST),
    ],
)
async def test_invalid_one_time_runs_are_refused(
    harness: Harness, script_id: str, run_at: datetime, kind: ScheduleErrorKind
) -> None:
    harness.write_script("job")
    harness.write_script("broken", timeout="never")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    with pytest.raises(ScheduleError) as raised:
        await scheduler.create_one_time_run(script_id, run_at, {})
    assert raised.value.kind is kind
    assert raised.value.script_id == script_id
    assert script_id in str(raised.value)
    assert await scheduler.pending_one_time_runs() == []


async def test_one_time_run_with_wrong_parameters_lists_every_problem(harness: Harness) -> None:
    params = [{"name": "count", "label": "Count", "type": "number", "required": True}]
    harness.write_script("job", params=params)
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    with pytest.raises(InvalidParamsError) as raised:
        await scheduler.create_one_time_run("job", warsaw(13, 0), {"nope": 1})
    assert set(raised.value.errors) == {
        ParamError("nope", ParamErrorCode.UNKNOWN),
        ParamError("count", ParamErrorCode.REQUIRED),
    }
    assert await scheduler.pending_one_time_runs() == []


async def test_one_time_run_can_be_cancelled_while_pending(harness: Harness) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(13, 0), {})
    assert await scheduler.cancel_one_time_run("job", row.id) is True
    assert await scheduler.cancel_one_time_run("job", row.id) is False
    assert await scheduler.cancel_one_time_run("job", 9999) is False
    assert (await harness.row(row.id)).status is ScheduledRunStatus.CANCELLED
    assert scheduler.next_run("job") is None
    await at(harness, scheduler, warsaw(13, 0))
    assert harness.runs.started == []


async def test_started_one_time_run_cannot_be_cancelled(harness: Harness) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(13, 0), {})
    await at(harness, scheduler, warsaw(13, 0))
    assert await scheduler.cancel_one_time_run("job", row.id) is False
    assert (await harness.row(row.id)).status is ScheduledRunStatus.STARTED


async def test_one_time_runs_missed_while_down_are_skipped_at_startup(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    first = await harness.scheduler()
    missed = await first.create_one_time_run("job", warsaw(12, 30), {})
    future = await first.create_one_time_run("job", warsaw(14, 0), {})
    await first.stop()
    # The app comes back at 13:00.
    harness.clock.set(warsaw(13, 0))
    second = await harness.scheduler()
    stored = await harness.row(missed.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == MISSED_REASON
    assert "Skipped 1 one-time run(s) missed while the app was down" in caplog.text
    assert second.next_run("job") == warsaw(14, 0)
    await at(harness, second, warsaw(14, 0))
    assert harness.runs.started == [StartedRun("job", RunTrigger.ONCE, {})]
    assert (await harness.row(future.id)).status is ScheduledRunStatus.STARTED


async def test_one_time_run_reached_too_late_is_skipped(harness: Harness) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    await at(harness, scheduler, warsaw(12, 35))
    assert harness.runs.started == []
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == LATE_REASON


async def test_one_time_run_of_a_removed_script_is_skipped_with_the_reason(
    harness: Harness,
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    harness.runs.refuse["job"] = "unknown script 'job'"
    await at(harness, scheduler, warsaw(12, 30))
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == "unknown script 'job'"
    assert stored.run_id is None


async def test_failing_one_time_run_is_skipped_and_others_still_start(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("crashing")
    harness.write_script("fine")
    await harness.registry.reload()
    harness.runs.crash.add("crashing")
    scheduler = await harness.scheduler()
    crashing = await scheduler.create_one_time_run("crashing", warsaw(12, 30), {})
    await scheduler.create_one_time_run("fine", warsaw(12, 30), {})
    await at(harness, scheduler, warsaw(12, 30))
    assert [run.script_id for run in harness.runs.started] == ["fine"]
    stored = await harness.row(crashing.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == "internal error; see the app log"
    assert f"Starting one-time run {crashing.id} of crashing failed" in caplog.text


async def test_timestamps_are_stored_in_utc(harness: Harness) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    await scheduler.create_one_time_run("job", warsaw(13, 0), {})
    async with harness.sessionmaker() as session:
        raw = (await session.execute(text("SELECT run_at FROM scheduled_runs"))).scalar_one()
    assert str(raw).startswith("2026-07-01 11:00:00")


# The background loop


async def test_loop_starts_cron_runs_when_the_clock_reaches_them(harness: Harness) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    await harness.scheduler(loop=True)
    await harness.clock.advance(timedelta(seconds=30))
    await harness.runs.wait_started(1)
    assert harness.runs.started == [StartedRun("tick", RunTrigger.CRON, {})]
    await harness.clock.advance(timedelta(minutes=1))
    await harness.runs.wait_started(2)


async def test_loop_wakes_up_for_a_new_one_time_run(harness: Harness) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler(loop=True)
    await scheduler.create_one_time_run("job", START + timedelta(seconds=10), {})
    await harness.clock.advance(timedelta(seconds=10))
    await harness.runs.wait_started(1)
    assert harness.runs.started == [StartedRun("job", RunTrigger.ONCE, {})]


async def test_loop_sleeps_at_most_a_minute(harness: Harness) -> None:
    harness.write_script("daily", "0 3 * * *")
    await harness.registry.reload()
    await harness.scheduler(loop=True)
    await asyncio.wait_for(harness.clock.slept.wait(), 5)
    assert harness.clock.sleeps[0] == START + timedelta(minutes=1)


async def test_loop_survives_a_failing_pass(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler(loop=True)
    original = scheduler.fire_due
    calls = 0

    async def failing_once() -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            msg = "database is locked"
            raise RuntimeError(msg)
        return await original()

    monkeypatch.setattr(scheduler, "fire_due", failing_once)
    await scheduler.create_one_time_run("job", START + timedelta(seconds=10), {})
    await harness.clock.advance(timedelta(seconds=10))
    await harness.runs.wait_started(1)
    assert "Scheduler pass failed" in caplog.text


async def test_stop_ends_the_loop_and_no_run_starts_afterwards(harness: Harness) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler(loop=True)
    await scheduler.stop()
    await harness.clock.advance(timedelta(minutes=5))
    await asyncio.sleep(0)
    assert harness.runs.started == []
    await scheduler.stop()  # stopping twice is harmless


# With the real run service


async def test_scheduled_runs_go_through_the_run_service(
    harness: Harness, env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env.setenv("SCRIPTS_DIR", str(harness.scripts_dir))
    env.setenv("DATA_DIR", str(tmp_path / "data"))
    env.setenv("CONFIG_DIR", str(tmp_path))
    settings = load_settings()
    service = RunService(
        settings=settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=RecordingDispatcher(),
        secrets=SecretsEnvProvider(tmp_path / "secrets.env"),
        inherited_environment={"PATH": os.environ["PATH"]},
    )
    await service.start()
    harness.write_script("slow", "* * * * *", params=[{"name": "n", "label": "N", "type": "text"}])
    (harness.scripts_dir / "slow" / "run.sh").write_text("echo $RUN_TRIGGER $PARAM_N\nsleep 30\n")
    await harness.registry.reload()
    scheduler = Scheduler(
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        runs=service,
        timezone=WARSAW,
        clock=harness.clock,
    )
    try:
        await scheduler.load()
        once = await scheduler.create_one_time_run("slow", warsaw(12, 1), {"n": "x"})
        # The cron run starts; the one-time run due at the same time is skipped by the
        # script's concurrency policy (skip), as any other run would be.
        await at(harness, scheduler, warsaw(12, 1))
        async with harness.sessionmaker() as session:
            runs = (await session.scalars(select(Run).order_by(Run.id))).all()
        assert [(run.trigger, run.status) for run in runs] == [
            (RunTrigger.CRON, RunStatus.RUNNING),
            (RunTrigger.ONCE, RunStatus.SKIPPED),
        ]
        assert runs[1].params == {"n": "x"}
        stored = await harness.row(once.id)
        assert stored.status is ScheduledRunStatus.STARTED
        assert stored.run_id == runs[1].id
    finally:
        await scheduler.stop()
        await service.aclose()


# Daylight saving time, end to end through the scheduler (Europe/Warsaw, 2026)


async def drive(
    harness: Harness, scheduler: Scheduler, script_id: str, count: int
) -> list[datetime]:
    """Jump the clock from fire time to fire time like the loop does; return the fire times."""
    fired: list[datetime] = []
    for _ in range(count):
        next_at = scheduler.next_run(script_id)
        assert next_at is not None
        assert next_at > harness.clock.now()
        await at(harness, scheduler, next_at)
        fired.append(next_at)
    return fired


async def test_spring_change_fires_the_skipped_time_once_and_never_in_the_past(
    harness: Harness,
) -> None:
    harness.write_script("nightly", "30 2 * * *")
    await harness.registry.reload()
    harness.clock.set(datetime(2026, 3, 28, 23, 0, tzinfo=UTC))  # 00:00 CET on the change day
    scheduler = await harness.scheduler()
    nightly = await drive(harness, scheduler, "nightly", 2)
    assert nightly == [
        datetime(2026, 3, 29, 1, 30, tzinfo=UTC),  # 03:30 CEST, shifted by the gap
        datetime(2026, 3, 30, 0, 30, tzinfo=UTC),  # 02:30 CEST the next night
    ]
    assert len(harness.runs.started) == 2


async def test_spring_change_frequent_schedule_has_no_duplicate_fire_times(
    harness: Harness,
) -> None:
    harness.write_script("frequent", "*/30 * * * *")
    await harness.registry.reload()
    harness.clock.set(datetime(2026, 3, 29, 0, 15, tzinfo=UTC))  # 01:15 CET
    scheduler = await harness.scheduler()
    fired = await drive(harness, scheduler, "frequent", 4)
    assert fired == [
        datetime(2026, 3, 29, 0, 30, tzinfo=UTC),  # 01:30 CET
        datetime(2026, 3, 29, 1, 0, tzinfo=UTC),  # 03:00 CEST (02:00 skipped, same instant)
        datetime(2026, 3, 29, 1, 30, tzinfo=UTC),  # 03:30 CEST (02:30 skipped, same instant)
        datetime(2026, 3, 29, 2, 0, tzinfo=UTC),  # 04:00 CEST
    ]
    assert len(harness.runs.started) == 4


async def test_start_just_after_the_spring_change_still_fires_the_shifted_time(
    harness: Harness,
) -> None:
    harness.write_script("nightly", "30 2 * * *")
    await harness.registry.reload()
    harness.clock.set(datetime(2026, 3, 29, 1, 10, tzinfo=UTC))  # 03:10 CEST
    scheduler = await harness.scheduler()
    assert scheduler.next_run("nightly") == datetime(2026, 3, 29, 1, 30, tzinfo=UTC)
    await at(harness, scheduler, datetime(2026, 3, 29, 1, 30, tzinfo=UTC))
    # Asked again right at 03:30, the next fire is the next night, not 03:30 again.
    assert scheduler.next_run("nightly") == datetime(2026, 3, 30, 0, 30, tzinfo=UTC)
    await scheduler.fire_due()
    assert len(harness.runs.started) == 1


async def test_autumn_change_fires_the_repeated_time_once(harness: Harness) -> None:
    harness.write_script("nightly", "30 2 * * *")
    await harness.registry.reload()
    harness.clock.set(datetime(2026, 10, 24, 22, 0, tzinfo=UTC))  # 00:00 CEST on the change day
    scheduler = await harness.scheduler()
    fired = await drive(harness, scheduler, "nightly", 2)
    assert fired == [
        datetime(2026, 10, 25, 0, 30, tzinfo=UTC),  # first 02:30 (CEST)
        datetime(2026, 10, 26, 1, 30, tzinfo=UTC),  # 02:30 CET the next night
    ]
    # The second 02:30 of the change night (01:30 UTC) passed without a run.
    assert len(harness.runs.started) == 2


# Races, late wakes and failures


async def test_reload_during_a_pass_is_not_overwritten(harness: Harness) -> None:
    harness.write_script("a-first", "* * * * *")
    harness.write_script("b-second", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()

    async def change_b(script_id: str) -> None:
        if script_id == "a-first":
            harness.write_script("b-second", "30 * * * *")
            await harness.registry.reload()

    harness.runs.on_start = change_b
    await at(harness, scheduler, warsaw(12, 1))
    assert [run.script_id for run in harness.runs.started] == ["a-first"]
    assert scheduler.next_run("b-second") == warsaw(12, 30)


async def test_reload_removing_a_schedule_during_a_pass_stops_it(harness: Harness) -> None:
    harness.write_script("a-first", "* * * * *")
    harness.write_script("b-second", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()

    async def unschedule_b(script_id: str) -> None:
        if script_id == "a-first":
            harness.write_script("b-second", timeout="never")
            await harness.registry.reload()

    harness.runs.on_start = unschedule_b
    await at(harness, scheduler, warsaw(12, 1))
    assert [run.script_id for run in harness.runs.started] == ["a-first"]
    assert scheduler.next_run("b-second") is None


async def test_late_wake_skips_the_missed_time_and_fires_the_current_one(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    # 12:01 is 60.3 s late, 12:02 is due.
    await at(harness, scheduler, warsaw(12, 2) + timedelta(milliseconds=300))
    assert len(harness.runs.started) == 1
    assert "1 cron run(s) of tick from 2026-07-01 10:01:00+00:00 missed" in caplog.text
    assert scheduler.next_run("tick") == warsaw(12, 3)


async def test_every_time_within_the_grace_fires(harness: Harness) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    # At 12:02:00 both 12:01 (exactly a minute late) and 12:02 are within the grace.
    await at(harness, scheduler, warsaw(12, 2))
    assert len(harness.runs.started) == 1
    assert scheduler.next_run("tick") == warsaw(12, 2)
    await scheduler.fire_due()
    assert len(harness.runs.started) == 2
    assert scheduler.next_run("tick") == warsaw(12, 3)


async def test_early_wake_then_on_time_starts_exactly_one_run(harness: Harness) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    await at(harness, scheduler, warsaw(12, 1) - timedelta(milliseconds=10))
    assert harness.runs.started == []
    await at(harness, scheduler, warsaw(12, 1) + timedelta(milliseconds=1))
    await scheduler.fire_due()
    assert len(harness.runs.started) == 1


async def test_many_missed_times_are_counted_with_a_limit(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("tick", "* * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    # Two days later, e.g. after the host was suspended.
    await at(harness, scheduler, warsaw(12, 0, 30, day=3))
    assert len(harness.runs.started) == 1  # 12:00 on day 3, within the grace
    assert "1000+ cron run(s) of tick" in caplog.text
    assert scheduler.next_run("tick") == warsaw(12, 1, day=3)


async def test_load_twice_subscribes_once_and_stop_unsubscribes(harness: Harness) -> None:
    harness.write_script("tick", "0 * * * *")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    await scheduler.load()
    calls = 0
    original = scheduler._refresh_cron

    def counting() -> None:
        nonlocal calls
        calls += 1
        original()

    scheduler._refresh_cron = counting  # type: ignore[method-assign]  # count reload callbacks
    await harness.registry.reload()
    assert calls == 1
    await scheduler.stop()
    await harness.registry.reload()
    assert calls == 1


async def test_one_time_run_cannot_be_cancelled_while_it_is_being_started(
    harness: Harness,
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    results: list[bool] = []

    async def cancel(script_id: str) -> None:
        results.append(await scheduler.cancel_one_time_run("job", row.id))

    harness.runs.on_start = cancel
    await at(harness, scheduler, warsaw(12, 30))
    assert results == [False]
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.STARTED
    assert stored.run_id == 1


async def test_one_time_run_cancelled_outside_the_scheduler_is_not_reported_skipped(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    async with harness.sessionmaker() as session:
        stored = await session.get(ScheduledRun, row.id)
        assert stored is not None
        stored.status = ScheduledRunStatus.CANCELLED
        await session.commit()
    await at(harness, scheduler, warsaw(12, 40))
    assert "skipped" not in caplog.text
    assert (await harness.row(row.id)).status is ScheduledRunStatus.CANCELLED


async def test_failure_before_the_start_keeps_the_one_time_run_for_a_later_pass(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    harness.runs.refuse["job"] = "secret TOKEN is missing"
    original = scheduler._finish_pending

    async def locked(scheduled_run_id: int, **values: object) -> bool:
        msg = "database is locked"
        raise RuntimeError(msg)

    monkeypatch.setattr(scheduler, "_finish_pending", locked)
    harness.clock.set(warsaw(12, 30))
    assert await scheduler.fire_due() is False
    assert scheduler.next_run("job") == warsaw(12, 30)
    monkeypatch.setattr(scheduler, "_finish_pending", original)
    assert await scheduler.fire_due() is True
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == "secret TOKEN is missing"


async def test_one_time_run_whose_start_was_not_recorded_is_skipped_at_the_next_start(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})

    async def locked(scheduled_run_id: int, **values: object) -> bool:
        msg = "database is locked"
        raise RuntimeError(msg)

    monkeypatch.setattr(scheduler, "_finish_pending", locked)
    harness.clock.set(warsaw(12, 30))
    assert await scheduler.fire_due() is False
    assert len(harness.runs.started) == 1
    assert f"Recording one-time run {row.id} as started (run 1) failed" in caplog.text
    # Not retried: the run has started.
    assert scheduler.next_run("job") is None
    await scheduler.fire_due()
    assert len(harness.runs.started) == 1
    await scheduler.stop()
    harness.clock.set(warsaw(12, 31))
    restarted = await harness.scheduler()
    assert restarted.next_run("job") is None
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == MISSED_REASON


async def test_one_time_run_interrupted_while_starting_is_skipped_at_the_next_start(
    harness: Harness,
) -> None:
    harness.write_script("job")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    harness.runs.cancel.add("job")
    harness.clock.set(warsaw(12, 30))
    with pytest.raises(asyncio.CancelledError):
        await scheduler.fire_due()
    assert harness.runs.started == []
    await scheduler.stop()
    harness.clock.set(warsaw(12, 35))
    await harness.scheduler()
    stored = await harness.row(row.id)
    assert stored.status is ScheduledRunStatus.SKIPPED
    assert stored.reason == MISSED_REASON


async def test_autumn_change_keeps_hourly_wildcards_on_real_time(harness: Harness) -> None:
    harness.write_script("frequent", "*/30 * * * *")
    await harness.registry.reload()
    harness.clock.set(datetime(2026, 10, 24, 23, 45, tzinfo=UTC))  # 01:45 CEST
    scheduler = await harness.scheduler()
    fired = await drive(harness, scheduler, "frequent", 5)
    assert fired == [
        datetime(2026, 10, 25, 0, 0, tzinfo=UTC),  # 02:00 CEST
        datetime(2026, 10, 25, 0, 30, tzinfo=UTC),  # 02:30 CEST
        datetime(2026, 10, 25, 1, 0, tzinfo=UTC),  # 02:00 CET, the repeated hour
        datetime(2026, 10, 25, 1, 30, tzinfo=UTC),  # 02:30 CET
        datetime(2026, 10, 25, 2, 0, tzinfo=UTC),  # 03:00 CET
    ]
    assert len(harness.runs.started) == 5


# Script-scoped access for the web pages


async def test_one_time_run_of_another_script_cannot_be_cancelled(harness: Harness) -> None:
    harness.write_script("job")
    harness.write_script("other")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    row = await scheduler.create_one_time_run("job", warsaw(13, 0), {})
    assert await scheduler.cancel_one_time_run("other", row.id) is False
    assert scheduler.next_run("job") == warsaw(13, 0)
    # Also when the run is no longer cached (as after a restart that reloaded it).
    await scheduler.load()
    scheduler._pending.clear()
    assert await scheduler.cancel_one_time_run("other", row.id) is False
    assert (await harness.row(row.id)).status is ScheduledRunStatus.PENDING


async def test_skipped_one_time_runs_are_listed_latest_first(harness: Harness) -> None:
    harness.write_script("job")
    harness.write_script("other")
    await harness.registry.reload()
    scheduler = await harness.scheduler()
    first = await scheduler.create_one_time_run("job", warsaw(12, 10), {})
    second = await scheduler.create_one_time_run("job", warsaw(12, 20), {})
    await scheduler.create_one_time_run("job", warsaw(12, 30), {})
    await scheduler.create_one_time_run("other", warsaw(12, 10), {})
    await at(harness, scheduler, warsaw(12, 25))  # all but 12:30 are too late
    skipped = await scheduler.skipped_one_time_runs("job", 5)
    assert [row.id for row in skipped] == [second.id, first.id]
    assert [row.reason for row in skipped] == [LATE_REASON, LATE_REASON]
    assert len(await scheduler.skipped_one_time_runs("job", 1)) == 1
