"""Tests for the run service: recording runs, events, masking, concurrency, startup and shutdown."""

import asyncio
import io
import logging
import os
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

import pytest
import yaml
from pydantic import SecretStr
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten import main
from marten.config import Settings, load_settings
from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.db.models import Run, RunStatus, RunTrigger
from marten.events.app_errors import AppErrorHandler
from marten.events.model import Event, EventLevel, EventType
from marten.logs.live import follow_log
from marten.logs.paths import log_path, run_folder
from marten.logs.retention import apply_retention
from marten.main import create_app
from marten.manifest import ManifestRegistry
from marten.masking import MASK, SecretsInUse
from marten.runner import service as service_module
from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest, ExecutionResult, Executor, LineCallback
from marten.runner.local import LocalExecutor
from marten.runner.output import OutputLine, StreamEnd
from marten.runner.secrets import SecretsEnvProvider
from marten.runner.service import (
    CANNOT_START_EXIT_CODE,
    INTERNAL_ERROR_LINE,
    STOPPED_LINE,
    RunService,
    StopResult,
)
from marten.scheduler.service import Scheduler
from tests.event_fakes import RecordingDispatcher
from tests.processes import wait_until_dead

SECRET = "super-secret-token-value"  # noqa: S105  # a test value, not a real secret
SENTINEL = "sentinel-app-secret-value"


@dataclass
class Harness:
    service: RunService
    events: RecordingDispatcher
    sessionmaker: async_sessionmaker[AsyncSession]
    registry: ManifestRegistry
    settings: Settings
    scripts_dir: Path

    def add_script(self, script_id: str, body: str, **manifest: Any) -> Path:
        """Write a script folder with ``run.sh`` (or the given command) and its manifest."""
        folder = self.scripts_dir / script_id
        folder.mkdir()
        run = manifest.pop("run", {"target": "local", "command": "run.sh"})
        (folder / run["command"].split()[0]).write_text(body)
        data = {"name": script_id.title(), "run": run, **manifest}
        (folder / "script.yaml").write_text(yaml.safe_dump(data))
        return folder

    async def run(self, script_id: str, params: dict[str, Any] | None = None) -> Run:
        """Start a manual run, wait for it to end and return its row."""
        run_id = await self.service.start_run(script_id, RunTrigger.MANUAL, params or {})
        await asyncio.wait_for(self.service.wait(run_id), 30)
        return await self.row(run_id)

    async def row(self, run_id: int) -> Run:
        async with self.sessionmaker() as session:
            run = await session.get(Run, run_id)
        assert run is not None
        return run

    async def count_runs(self) -> int:
        async with self.sessionmaker() as session:
            return len((await session.scalars(select(Run))).all())

    def of_type(self, event_type: EventType) -> list[Event]:
        return [event for event in self.events.events if event.type is event_type]

    def lines(self) -> list[str]:
        return [str(event.properties["Line"]) for event in self.of_type(EventType.RUN_OUTPUT)]


@pytest.fixture
def settings(env: pytest.MonkeyPatch, tmp_path: Path) -> Settings:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("TZ", "Europe/Warsaw")
    return load_settings()


@pytest.fixture
async def harness(settings: Settings) -> AsyncIterator[Harness]:
    await asyncio.to_thread(upgrade_database, settings.data_dir)
    engine = create_engine(database_url(settings.data_dir))
    sessionmaker = create_sessionmaker(engine)
    registry = ManifestRegistry(settings.scripts_dir, {"host"})
    events = RecordingDispatcher()
    service = RunService(
        settings=settings,
        sessionmaker=sessionmaker,
        registry=registry,
        events=events,
        secrets=SecretsEnvProvider(settings.config_dir / "secrets.env"),
        inherited_environment={
            "PATH": os.environ["PATH"],
            "HOME": str(settings.data_dir),
            "APP_SECRET_KEY": SENTINEL,
        },
        executors={"local": LocalExecutor(kill_grace=0.5, cancel_grace=0.5, drain_timeout=2)},
    )
    await service.start()
    harness = Harness(service, events, sessionmaker, registry, settings, settings.scripts_dir)
    yield harness
    # Tests may replace the service, e.g. with the gated fixture; close the current one.
    await harness.service.aclose()
    await engine.dispose()


async def test_successful_run_is_recorded_with_events(harness: Harness) -> None:
    harness.add_script("hello", 'echo "hello $RUN_TRIGGER $RUN_ID"\n')
    await harness.registry.reload()
    run = await harness.run("hello")
    assert run.status is RunStatus.SUCCEEDED
    assert run.exit_code == 0
    assert run.trigger is RunTrigger.MANUAL
    assert run.target == "local"
    assert run.started_at is not None
    assert run.finished_at is not None
    assert run.finished_at >= run.started_at
    assert run.duration_ms is not None
    assert run.duration_ms >= 0
    types = [event.type for event in harness.events.events]
    assert types == [EventType.RUN_STARTED, EventType.RUN_OUTPUT, EventType.RUN_FINISHED]
    assert harness.lines() == [f"hello manual {run.id}"]
    finished = harness.of_type(EventType.RUN_FINISHED)[0]
    assert finished.properties["RunId"] == run.id
    assert finished.properties["Script"] == "hello"
    assert finished.properties["Trigger"] == "manual"
    assert finished.properties["Target"] == "local"
    assert finished.properties["DurationMs"] == run.duration_ms
    assert harness.service.output(run.id) is None


async def test_failed_run_records_the_exit_code(harness: Harness) -> None:
    harness.add_script("broken", "echo oops >&2\nexit 3\n")
    await harness.registry.reload()
    run = await harness.run("broken")
    assert run.status is RunStatus.FAILED
    assert run.exit_code == 3
    [output] = harness.of_type(EventType.RUN_OUTPUT)
    assert output.level is EventLevel.WARNING
    [failed] = harness.of_type(EventType.RUN_FAILED)
    assert failed.properties["ExitCode"] == 3
    assert failed.level is EventLevel.ERROR


async def test_stdout_lines_are_information_and_stderr_lines_warnings(harness: Harness) -> None:
    harness.add_script("mixed", "echo out\necho err >&2\n")
    await harness.registry.reload()
    await harness.run("mixed")
    levels = {
        str(event.properties["Line"]): event.level
        for event in harness.of_type(EventType.RUN_OUTPUT)
    }
    assert levels == {"out": EventLevel.INFORMATION, "err": EventLevel.WARNING}


async def test_timed_out_run(harness: Harness) -> None:
    harness.add_script("slow", "echo begin\nsleep 300\n", timeout="1s")
    await harness.registry.reload()
    run = await harness.run("slow")
    assert run.status is RunStatus.TIMED_OUT
    assert run.duration_ms is not None
    assert 1000 <= run.duration_ms < 10000
    [timed_out] = harness.of_type(EventType.RUN_TIMED_OUT)
    assert timed_out.properties["DurationMs"] == run.duration_ms


async def test_environment_has_params_run_values_and_listed_secrets_only(
    harness: Harness,
) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(
        f"TOKEN={SECRET}\nUNLISTED=not-for-this-script\n"
    )
    params = [
        {"name": "count", "label": "Count", "type": "number"},
        {"name": "dry_run", "label": "Dry run", "type": "checkbox"},
        {"name": "title", "label": "Title", "type": "text", "default": "Untitled"},
    ]
    harness.add_script("envy", "env | sort\n", params=params, secrets=["TOKEN"])
    await harness.registry.reload()
    run = await harness.run("envy", {"count": 3, "dry_run": True})
    assert run.params == {"count": 3, "dry_run": True, "title": "Untitled"}
    pairs = [line.partition("=") for line in harness.lines()]
    environment = {name: value for name, _, value in pairs}
    output_dir = harness.settings.data_dir / "runs" / "envy" / str(run.id) / "output"
    assert environment["PARAM_COUNT"] == "3"
    assert environment["PARAM_DRY_RUN"] == "true"
    assert environment["PARAM_TITLE"] == "Untitled"
    assert environment["RUN_ID"] == str(run.id)
    assert environment["RUN_TRIGGER"] == "manual"
    assert environment["RUN_OUTPUT_DIR"] == str(output_dir)
    assert environment["TZ"] == "Europe/Warsaw"
    assert environment["UV_CACHE_DIR"] == str(harness.settings.data_dir / "uv-cache")
    assert environment["UV_PYTHON_DOWNLOADS"] == "never"
    assert environment["TOKEN"] == MASK
    assert "UNLISTED" not in environment
    assert "APP_SECRET_KEY" not in environment
    assert output_dir.is_dir()


async def test_secrets_are_masked_for_subscribers_and_events(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script(
        "leaky", 'echo "token=$TOKEN"\necho "$TOKEN" >&2\n', secrets=["TOKEN"],
    )  # fmt: skip
    await harness.registry.reload()
    with caplog.at_level(logging.WARNING):
        run_id = await harness.service.start_run("leaky", RunTrigger.MANUAL, {})
    broker = harness.service.output(run_id)
    assert broker is not None
    queue = broker.subscribe()
    await harness.service.wait(run_id)
    received = []
    while not queue.empty():
        received.append(queue.get_nowait())
    texts = sorted(item.text for item in received if isinstance(item, OutputLine))
    assert texts == sorted([f"token={MASK}", MASK])
    assert received[-1] is StreamEnd.CLOSED
    assert sorted(harness.lines()) == texts
    assert SECRET not in caplog.text


async def test_secret_crossing_the_display_split_is_masked(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    # Unmasked, this line is longer than one display piece; masked, it fits into one.
    body = "printf 'a%.0s' $(seq 1 65520)\necho \"$TOKEN tail\"\n"
    harness.add_script("fits", body, secrets=["TOKEN"])
    # Masked, this line still needs two pieces; the cut falls inside the mask.
    body = "printf 'a%.0s' $(seq 1 65534)\necho \"$TOKEN\"\n"
    harness.add_script("splits", body, secrets=["TOKEN"])
    await harness.registry.reload()

    await harness.run("fits")
    assert harness.lines() == ["a" * 65520 + f"{MASK} tail"]

    harness.events.events.clear()
    await harness.run("splits")
    pieces = harness.lines()
    assert len(pieces) == 2
    assert "".join(pieces) == "a" * 65534 + MASK
    assert not any(part in piece for piece in pieces for part in ("super", "token-value"))


async def test_secret_too_short_to_mask_prevents_the_run(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text("PIN=123\n")
    harness.add_script("pin", "true\n", secrets=["PIN"])
    await harness.registry.reload()
    with pytest.raises(RunStartError, match="cannot be masked in output: PIN"):
        await harness.service.start_run("pin", RunTrigger.MANUAL, {})
    assert await harness.count_runs() == 0


async def test_missing_secret_prevents_the_run(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"OTHER={SECRET}\n")
    harness.add_script("needs", "true\n", secrets=["TOKEN"])
    await harness.registry.reload()
    with pytest.raises(RunStartError, match="secret\\(s\\) not found: TOKEN") as info:
        await harness.service.start_run("needs", RunTrigger.MANUAL, {})
    assert SECRET not in str(info.value)
    assert await harness.count_runs() == 0
    assert harness.events.events == []


async def test_secret_clashing_with_run_variables_prevents_the_run(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text("RUN_ID=1234\n")
    harness.add_script("clash", "true\n", secrets=["RUN_ID"])
    await harness.registry.reload()
    with pytest.raises(RunStartError, match="RUN_ID"):
        await harness.service.start_run("clash", RunTrigger.MANUAL, {})


@pytest.mark.parametrize(
    ("script_id", "params", "message"),
    [
        ("missing", {}, "unknown script 'missing'"),
        ("invalid", {}, "invalid script.yaml"),
        ("remote", {}, "'host' is not supported yet"),
        ("plain", {"nope": "x"}, "unknown parameter"),
    ],
)
async def test_bad_requests_are_rejected_before_anything_is_recorded(
    harness: Harness, script_id: str, params: dict[str, Any], message: str
) -> None:
    harness.add_script("plain", "true\n")
    harness.add_script("remote", "", run={"target": "host", "command": "backup.sh --now"})
    (harness.scripts_dir / "invalid").mkdir()
    (harness.scripts_dir / "invalid" / "script.yaml").write_text("name: [broken\n")
    await harness.registry.reload()
    with pytest.raises(RunStartError, match=message):
        await harness.service.start_run(script_id, RunTrigger.MANUAL, params)
    assert await harness.count_runs() == 0


async def test_runs_left_running_are_interrupted_at_startup(harness: Harness) -> None:
    async with harness.sessionmaker() as session:
        for status in (RunStatus.RUNNING, RunStatus.QUEUED, RunStatus.SUCCEEDED):
            session.add(
                Run(script_id="old", trigger=RunTrigger.CRON, target="local", status=status)
            )
        await session.commit()
    await harness.service.start()
    async with harness.sessionmaker() as session:
        runs = (await session.scalars(select(Run).order_by(Run.id))).all()
    assert [run.status for run in runs] == [
        RunStatus.INTERRUPTED,
        RunStatus.INTERRUPTED,
        RunStatus.SUCCEEDED,
    ]
    assert runs[0].finished_at is not None
    assert runs[2].finished_at is None


async def test_shutdown_interrupts_running_processes(harness: Harness) -> None:
    folder = harness.add_script("forever", "echo $$ > main.pid\necho started\nsleep 300\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("forever", RunTrigger.MANUAL, {})
    broker = harness.service.output(run_id)
    assert broker is not None
    queue = broker.subscribe()
    first = await asyncio.wait_for(queue.get(), 10)
    assert isinstance(first, OutputLine)
    await asyncio.wait_for(harness.service.aclose(), 10)
    run = await harness.row(run_id)
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert await asyncio.wait_for(queue.get(), 1) is StreamEnd.CLOSED
    pid = int((folder / "main.pid").read_text())
    assert await wait_until_dead(pid)
    assert [event.type for event in harness.events.events][-1] is EventType.RUN_OUTPUT
    with pytest.raises(RunStartError, match="shutting down"):
        await harness.service.start_run("forever", RunTrigger.MANUAL, {})


class FailingExecutor:
    def __init__(self, error: Exception) -> None:
        self.error = error

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        raise self.error


def with_executor(
    harness: Harness, executor: Executor, secrets_in_use: SecretsInUse | None = None
) -> RunService:
    return RunService(
        settings=harness.settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=harness.events,
        secrets=SecretsEnvProvider(harness.settings.config_dir / "secrets.env"),
        inherited_environment={},
        executors={"local": executor},
        secrets_in_use=secrets_in_use,
    )


async def test_process_that_cannot_start_fails_the_run(harness: Harness) -> None:
    harness.add_script("nostart", "true\n")
    await harness.registry.reload()
    harness.service = with_executor(harness, FailingExecutor(RunStartError("cannot start bash")))
    run = await harness.run("nostart")
    assert run.status is RunStatus.FAILED
    assert run.exit_code == CANNOT_START_EXIT_CODE
    assert harness.lines() == ["marten: cannot start bash"]
    [failed] = harness.of_type(EventType.RUN_FAILED)
    assert failed.properties["ExitCode"] == CANNOT_START_EXIT_CODE


async def test_unexpected_runner_errors_fail_the_run_without_crashing(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.add_script("buggy", "true\n")
    await harness.registry.reload()
    harness.service = with_executor(harness, FailingExecutor(RuntimeError(f"bug {SECRET}")))
    run = await harness.run("buggy")
    assert run.status is RunStatus.FAILED
    assert run.exit_code == CANNOT_START_EXIT_CODE
    assert run.finished_at is not None
    assert run.duration_ms is not None
    assert "Run 1 of buggy failed in the runner" in caplog.text
    assert any(record.exc_info for record in caplog.records if record.levelname == "ERROR")
    types = [event.type for event in harness.events.events]
    assert types == [EventType.RUN_STARTED, EventType.RUN_OUTPUT, EventType.RUN_FAILED]
    assert harness.lines() == [INTERNAL_ERROR_LINE]
    [failed] = harness.of_type(EventType.RUN_FAILED)
    assert failed.properties["ExitCode"] == CANNOT_START_EXIT_CODE
    assert failed.properties["DurationMs"] == run.duration_ms
    [text] = log_lines(harness, "buggy", run.id)
    assert text.endswith(" err | marten: internal error")
    assert SECRET not in str(harness.events.events)


async def test_unexpected_error_preparing_the_run_fails_it(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_environment(*args: object, **kwargs: object) -> dict[str, str]:
        raise UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed")

    monkeypatch.setattr(service_module, "build_environment", broken_environment)
    harness.add_script("unprepared", "echo should not run\n")
    await harness.registry.reload()
    run = await harness.run("unprepared")
    assert run.status is RunStatus.FAILED
    assert run.exit_code == CANNOT_START_EXIT_CODE
    assert harness.lines() == [INTERNAL_ERROR_LINE]
    assert len(harness.of_type(EventType.RUN_FAILED)) == 1


async def test_run_is_released_when_its_failure_cannot_be_recorded(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service_module, "FINISH_RETRY_DELAY", 0)
    harness.add_script("doomed", "true\n", concurrency="queue")
    await harness.registry.reload()

    async def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk on fire")

    with (
        patch.object(harness.service, "_request", broken),
        patch.object(harness.service, "_on_line", broken),
        patch.object(harness.service, "_finish", broken),
    ):
        first = await harness.service.start_run("doomed", RunTrigger.MANUAL, {})
        await asyncio.wait_for(harness.service.wait(first), 30)
    assert harness.service.live_log(first) is None
    assert f"Cannot write the internal error to the log of run {first}" in caplog.text
    assert f"Cannot record the end of run {first} of doomed" in caplog.text
    assert (await harness.row(first)).status is RunStatus.RUNNING
    # The script is not blocked: a queued run would wait for the first one forever.
    second = await harness.run("doomed")
    assert second.status is RunStatus.SUCCEEDED


async def test_app_lifespan_provides_the_run_service_and_scheduler_and_protects_the_process(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(main, "make_process_undumpable", lambda: calls.append("undumpable"))
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.runs, RunService)
        assert isinstance(app.state.scheduler, Scheduler)
    assert calls == ["undumpable"]


async def test_app_lifespan_masks_the_app_log(settings: Settings) -> None:
    # A neutral name, so code scanning does not read this test's logging as a leak.
    marker = "lifespan-masking-marker-0123456789abcdef"
    settings = settings.model_copy(update={"app_secret_key": SecretStr(marker)})
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            logging.getLogger("marten.test").warning("the value is %s", marker)
        assert handler.filters == []
    finally:
        root.removeHandler(handler)
    assert f"the value is {MASK}\n" in stream.getvalue()
    assert marker not in stream.getvalue()


class BlockingSecrets:
    """A provider that waits until released, to start a run across a shutdown."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def get(self, names: Collection[str]) -> dict[str, str]:
        self.entered.set()
        await self.release.wait()
        return {}


async def test_run_requested_during_shutdown_is_refused(harness: Harness) -> None:
    harness.add_script("late", "echo should not run\n")
    await harness.registry.reload()
    secrets = BlockingSecrets()
    service = RunService(
        settings=harness.settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=harness.events,
        secrets=secrets,
        inherited_environment={},
    )
    request = asyncio.create_task(service.start_run("late", RunTrigger.MANUAL, {}))
    await asyncio.wait_for(secrets.entered.wait(), 5)
    await service.aclose()
    secrets.release.set()
    with pytest.raises(RunStartError, match="shutting down"):
        await request
    assert await harness.count_runs() == 0
    assert harness.events.events == []


class BlockingSessions:
    """A sessionmaker whose sessions open only once released, to record a run in shutdown."""

    def __init__(self, inner: async_sessionmaker[AsyncSession]) -> None:
        self.inner = inner
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[AsyncSession]:
        self.entered.set()
        await self.release.wait()
        async with self.inner() as session:
            yield session


async def test_run_recorded_during_shutdown_is_interrupted(harness: Harness) -> None:
    harness.add_script("late", "echo should not run\n")
    await harness.registry.reload()
    sessions = BlockingSessions(harness.sessionmaker)
    service = RunService(
        settings=harness.settings,
        # Only the context manager protocol of the sessionmaker is used.
        sessionmaker=cast(async_sessionmaker[AsyncSession], sessions),
        registry=harness.registry,
        events=harness.events,
        secrets=SecretsEnvProvider(harness.settings.config_dir / "secrets.env"),
        inherited_environment={},
    )
    request = asyncio.create_task(service.start_run("late", RunTrigger.MANUAL, {}))
    await asyncio.wait_for(sessions.entered.wait(), 5)
    await service.aclose()
    sessions.release.set()
    with pytest.raises(RunStartError, match="shutting down"):
        await request
    async with harness.sessionmaker() as session:
        [run] = (await session.scalars(select(Run))).all()
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert harness.events.events == []


class GatedExecutor:
    """Starts no process: each run prints one line and waits until the test releases it.

    A stop request ends a run that has not been released like a stopped process (SIGTERM);
    a released run ends with exit code 0 even if a stop was requested too.
    """

    def __init__(self) -> None:
        self.order: list[int] = []
        self.requests: dict[int, ExecutionRequest] = {}
        self.started: defaultdict[int, asyncio.Event] = defaultdict(asyncio.Event)
        self.release: defaultdict[int, asyncio.Event] = defaultdict(asyncio.Event)

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        run_id = int(request.environment["RUN_ID"])
        self.order.append(run_id)
        self.requests[run_id] = request
        self.started[run_id].set()
        await on_line("stdout", f"run {run_id}")
        waits = {
            asyncio.create_task(self.release[run_id].wait()),
            asyncio.create_task(request.stop.wait()),
        }
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in waits:
                task.cancel()
        if self.release[run_id].is_set():
            return ExecutionResult(exit_code=0)
        return ExecutionResult(exit_code=-15, stopped=True)

    async def wait_started(self, run_id: int) -> None:
        await asyncio.wait_for(self.started[run_id].wait(), 5)


@pytest.fixture
def gated(harness: Harness) -> GatedExecutor:
    """Replace the harness's service with one whose runs the test starts and ends."""
    executor = GatedExecutor()
    harness.service = with_executor(harness, executor)
    return executor


async def finish(harness: Harness, gated: GatedExecutor, run_id: int) -> Run:
    gated.release[run_id].set()
    await asyncio.wait_for(harness.service.wait(run_id), 5)
    return await harness.row(run_id)


def run_events(harness: Harness, run_id: int) -> list[EventType]:
    return [event.type for event in harness.events.events if event.properties["RunId"] == run_id]


PARAMS = [{"name": "label", "label": "Label", "type": "text", "default": "none"}]


async def test_skip_records_a_skipped_run_and_leaves_the_running_one_alone(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n", params=PARAMS)
    await harness.registry.reload()
    first = await harness.service.start_run("solo", RunTrigger.MANUAL, {"label": "first"})
    await gated.wait_started(first)

    second = await harness.service.start_run("solo", RunTrigger.CRON, {"label": "second"})

    skipped = await harness.row(second)
    assert skipped.status is RunStatus.SKIPPED
    assert skipped.trigger is RunTrigger.CRON
    assert skipped.target == "local"
    assert skipped.params == {"label": "second"}
    assert skipped.started_at is None
    assert skipped.finished_at is not None
    assert skipped.exit_code is None
    assert harness.service.output(second) is None
    [event] = harness.of_type(EventType.RUN_SKIPPED)
    assert event.level is EventLevel.WARNING
    assert event.properties["RunId"] == second
    assert event.properties["Script"] == "solo"
    assert event.properties["Trigger"] == "cron"
    assert run_events(harness, second) == [EventType.RUN_SKIPPED]

    assert (await harness.row(first)).status is RunStatus.RUNNING
    assert (await finish(harness, gated, first)).status is RunStatus.SUCCEEDED
    assert gated.order == [first]
    assert run_events(harness, first) == [
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_FINISHED,
    ]

    third = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(third)
    assert (await finish(harness, gated, third)).status is RunStatus.SUCCEEDED


async def test_queued_run_starts_when_the_running_one_ends(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", params=PARAMS, concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)

    second = await harness.service.start_run("line", RunTrigger.CRON, {"label": "later"})

    queued = await harness.row(second)
    assert queued.status is RunStatus.QUEUED
    assert queued.params == {"label": "later"}
    assert queued.started_at is None
    assert run_events(harness, second) == []
    assert harness.service.output(second) is not None

    ended = await finish(harness, gated, first)
    await gated.wait_started(second)
    running = await harness.row(second)
    assert running.status is RunStatus.RUNNING
    assert running.started_at is not None
    assert ended.finished_at is not None
    assert running.started_at >= ended.finished_at
    assert gated.requests[second].environment["PARAM_LABEL"] == "later"
    assert gated.requests[second].environment["RUN_TRIGGER"] == "cron"
    finished = await finish(harness, gated, second)
    assert finished.status is RunStatus.SUCCEEDED
    types = [event.type for event in harness.events.events]
    assert types == [
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_FINISHED,
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_FINISHED,
    ]
    assert harness.lines() == [f"run {first}", f"run {second}"]


async def test_queued_runs_start_in_request_order(harness: Harness, gated: GatedExecutor) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    run_ids = [await harness.service.start_run("line", RunTrigger.MANUAL, {}) for _ in range(4)]
    for run_id in run_ids:
        await gated.wait_started(run_id)
        assert gated.order[-1] == run_id
        statuses = [(await harness.row(other)).status for other in run_ids]
        assert statuses.count(RunStatus.RUNNING) == 1
        assert (await finish(harness, gated, run_id)).status is RunStatus.SUCCEEDED
    assert gated.order == run_ids


async def test_failed_insert_of_a_queued_run_keeps_the_next_one_waiting(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    record = harness.service._record
    entered = asyncio.Event()
    fail = asyncio.Event()

    async def failing_once(*args: Any, **kwargs: Any) -> Run:
        if not entered.is_set():
            entered.set()
            await fail.wait()
            raise OSError("database is locked")
        return await record(*args, **kwargs)

    with patch.object(harness.service, "_record", failing_once):
        second = asyncio.create_task(harness.service.start_run("line", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(entered.wait(), 5)
        # What the third run waits for: the end of the second one, reserved before its insert.
        second_ended = harness.service._last_run_ended["line"]
        third = await harness.service.start_run("line", RunTrigger.MANUAL, {})
        fail.set()
        with pytest.raises(OSError, match="database is locked"):
            await second

    # The third run waits for the first one, not for the second one that was never recorded.
    assert not second_ended.done()
    await asyncio.sleep(0.1)
    assert not second_ended.done()
    assert gated.order == [first]
    assert (await harness.row(third)).status is RunStatus.QUEUED
    assert (await finish(harness, gated, first)).status is RunStatus.SUCCEEDED
    await gated.wait_started(third)
    assert (await finish(harness, gated, third)).status is RunStatus.SUCCEEDED
    assert gated.order == [first, third]


async def test_failed_insert_of_a_queued_run_after_the_running_one_ended(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    entered = asyncio.Event()
    fail = asyncio.Event()

    async def failing(*args: Any, **kwargs: Any) -> Run:
        entered.set()
        await fail.wait()
        raise OSError("database is locked")

    with patch.object(harness.service, "_record", failing):
        second = asyncio.create_task(harness.service.start_run("line", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(entered.wait(), 5)
        await finish(harness, gated, first)
        fail.set()
        with pytest.raises(OSError, match="database is locked"):
            await second

    # Nothing is left waiting: the script is idle and a new run starts at once.
    third = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    assert (await harness.row(third)).status is RunStatus.RUNNING
    await gated.wait_started(third)
    assert (await finish(harness, gated, third)).status is RunStatus.SUCCEEDED


class PausingSessions:
    """A sessionmaker that, once the first session (the run's insert) has committed and
    closed, pauses forever so the test can cancel the request right after the commit.

    With ``pause_second``, the second session (marking the run ``interrupted``) waits for
    ``resume_second`` before it opens, so the test can cancel the request once more.
    """

    def __init__(self, inner: async_sessionmaker[AsyncSession], *, pause_second: bool) -> None:
        self.inner = inner
        self.pause_second = pause_second
        self.calls = 0
        self.committed = asyncio.Event()
        self.second_entered = asyncio.Event()
        self.resume_second = asyncio.Event()

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[AsyncSession]:
        self.calls += 1
        call = self.calls
        if call == 2 and self.pause_second:
            self.second_entered.set()
            await self.resume_second.wait()
        async with self.inner() as session:
            yield session
        if call == 1:
            self.committed.set()
            await asyncio.Event().wait()


async def newest_run(harness: Harness) -> Run:
    async with harness.sessionmaker() as session:
        run = (await session.scalars(select(Run).order_by(Run.id.desc()).limit(1))).first()
    assert run is not None
    return run


@pytest.mark.parametrize("queued", [False, True], ids=["running", "queued"])
async def test_start_cancelled_right_after_the_commit_interrupts_the_run(
    harness: Harness, gated: GatedExecutor, queued: bool
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {}) if queued else None
    if first is not None:
        await gated.wait_started(first)
    sessions = PausingSessions(harness.sessionmaker, pause_second=False)
    # Only the context manager protocol of the sessionmaker is used.
    with patch.object(harness.service, "_sessionmaker", sessions):
        request = asyncio.create_task(harness.service.start_run("line", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(sessions.committed.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

    run = await newest_run(harness)
    assert run.id != first
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert run_events(harness, run.id) == []
    if first is not None:
        assert (await finish(harness, gated, first)).status is RunStatus.SUCCEEDED
    # The script is idle again: the next run starts at once.
    nxt = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(nxt)
    assert (await finish(harness, gated, nxt)).status is RunStatus.SUCCEEDED
    assert gated.order == ([first] if first is not None else []) + [nxt]


async def test_start_cancelled_again_while_interrupting_the_run_still_interrupts_it(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    sessions = PausingSessions(harness.sessionmaker, pause_second=True)
    with patch.object(harness.service, "_sessionmaker", sessions):
        request = asyncio.create_task(harness.service.start_run("solo", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(sessions.committed.wait(), 5)
        request.cancel()
        await asyncio.wait_for(sessions.second_entered.wait(), 5)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
        run = await newest_run(harness)
        assert run.status is RunStatus.RUNNING
        sessions.resume_second.set()
        await asyncio.wait_for(harness.service.wait(run.id), 5)

    run = await harness.row(run.id)
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert gated.order == []


CommitWrapper = Callable[[AsyncSession, Callable[[], Awaitable[None]]], Awaitable[None]]


class WrappedFirstCommit:
    """A sessionmaker whose first session (the run's insert) commits through ``wrapper``,
    which gets the session and its real ``commit``."""

    def __init__(self, inner: async_sessionmaker[AsyncSession], wrapper: CommitWrapper) -> None:
        self.inner = inner
        self.wrapper = wrapper
        self.calls = 0

    @asynccontextmanager
    async def __call__(self) -> AsyncIterator[AsyncSession]:
        self.calls += 1
        async with self.inner() as session:
            if self.calls > 1:
                yield session
                return
            commit = session.commit

            async def wrapped() -> None:
                await self.wrapper(session, commit)

            with patch.object(session, "commit", wrapped):
                yield session


async def test_start_cancelled_during_a_commit_that_completes_interrupts_the_run(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    committed = asyncio.Event()

    async def commit_then_hang(
        session: AsyncSession, commit: Callable[[], Awaitable[None]]
    ) -> None:
        await commit()
        committed.set()
        await asyncio.Event().wait()

    sessions = WrappedFirstCommit(harness.sessionmaker, commit_then_hang)
    with patch.object(harness.service, "_sessionmaker", sessions):
        request = asyncio.create_task(harness.service.start_run("solo", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(committed.wait(), 5)
        # The commit is done, but the request is cancelled before its await returns.
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request

    run = await newest_run(harness)
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert gated.order == []


async def test_failed_commit_starts_no_interrupt_for_its_id(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()

    async def flush_then_fail(session: AsyncSession, commit: Callable[[], Awaitable[None]]) -> None:
        await session.flush()
        raise OperationalError("COMMIT", {}, Exception("database is locked"))

    sessions = WrappedFirstCommit(harness.sessionmaker, flush_then_fail)
    with (
        patch.object(harness.service, "_sessionmaker", sessions),
        pytest.raises(OperationalError, match="database is locked"),
    ):
        await harness.service.start_run("solo", RunTrigger.MANUAL, {})

    # The insert was flushed, so the run had an id, but only its own session was opened.
    assert sessions.calls == 1
    assert harness.service._tasks == {}
    assert await harness.count_runs() == 0


async def test_different_scripts_run_in_parallel(harness: Harness, gated: GatedExecutor) -> None:
    harness.add_script("one", "true\n")
    harness.add_script("two", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("one", RunTrigger.MANUAL, {})
    second = await harness.service.start_run("two", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    await gated.wait_started(second)
    assert (await harness.row(second)).status is RunStatus.RUNNING
    assert (await finish(harness, gated, second)).status is RunStatus.SUCCEEDED
    assert (await finish(harness, gated, first)).status is RunStatus.SUCCEEDED
    assert harness.of_type(EventType.RUN_SKIPPED) == []


async def test_shutdown_interrupts_queued_runs_which_never_start(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})

    await asyncio.wait_for(harness.service.aclose(), 5)

    for run_id in (first, second):
        run = await harness.row(run_id)
        assert run.status is RunStatus.INTERRUPTED
        assert run.finished_at is not None
    assert (await harness.row(second)).started_at is None
    assert gated.order == [first]
    assert run_events(harness, second) == []
    assert harness.service.output(second) is None


async def test_shutdown_waits_for_runs_that_are_deleting_old_runs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The run has ended, but its task still uses the database: shutting down must not
    # leave it behind, or the engine is disposed under it and its connection leaks (#90).
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def slow_retention(*args: Any) -> None:
        deleting.set()
        await release.wait()
        await apply_retention(*args)

    monkeypatch.setattr("marten.runner.service.apply_retention", slow_retention)
    harness.add_script("tidy", "true\n", keep_runs=1)
    await harness.registry.reload()
    run_id = await harness.service.start_run("tidy", RunTrigger.MANUAL, {})
    await asyncio.wait_for(deleting.wait(), 10)
    assert harness.service.live_log(run_id) is None

    closing = asyncio.create_task(harness.service.aclose())
    await asyncio.sleep(0.1)
    assert not closing.done()
    release.set()
    await asyncio.wait_for(closing, 5)
    assert (await harness.row(run_id)).status is RunStatus.SUCCEEDED


async def test_wait_returns_once_old_runs_are_deleted(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def slow_retention(*args: Any) -> None:
        deleting.set()
        await release.wait()
        await apply_retention(*args)

    monkeypatch.setattr("marten.runner.service.apply_retention", slow_retention)
    harness.add_script("tidy", "true\n", keep_runs=1)
    await harness.registry.reload()
    run_id = await harness.service.start_run("tidy", RunTrigger.MANUAL, {})
    await asyncio.wait_for(deleting.wait(), 10)

    waiting = asyncio.create_task(harness.service.wait(run_id))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    release.set()
    await asyncio.wait_for(waiting, 5)
    await asyncio.wait_for(harness.service.wait(run_id), 1)


async def test_shutdown_cancels_runs_that_take_too_long_to_delete_old_runs(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    deleting = asyncio.Event()
    session_closed = asyncio.Event()

    async def stuck_retention(*args: Any) -> None:
        try:
            async with harness.sessionmaker() as session:
                await session.execute(select(Run.id))
                deleting.set()
                await asyncio.Event().wait()
        finally:
            session_closed.set()

    monkeypatch.setattr("marten.runner.service.apply_retention", stuck_retention)
    monkeypatch.setattr("marten.runner.service.CLOSE_TIMEOUT", 0.1)
    harness.add_script("stuck", "true\n")
    await harness.registry.reload()
    await harness.service.start_run("stuck", RunTrigger.MANUAL, {})
    await asyncio.wait_for(deleting.wait(), 10)

    with caplog.at_level(logging.WARNING):
        await asyncio.wait_for(harness.service.aclose(), 5)
    assert session_closed.is_set()
    assert "Cancelling 1 run(s) still deleting old runs" in caplog.text


async def test_queued_run_interrupted_meanwhile_does_not_start(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    async with harness.sessionmaker() as session:
        await session.execute(
            update(Run).where(Run.id == second).values(status=RunStatus.INTERRUPTED)
        )
        await session.commit()

    await finish(harness, gated, first)
    await asyncio.wait_for(harness.service.wait(second), 5)

    assert (await harness.row(second)).status is RunStatus.INTERRUPTED
    assert gated.order == [first]
    assert run_events(harness, second) == []


async def test_queued_run_reads_its_secrets_when_it_starts(
    harness: Harness, gated: GatedExecutor
) -> None:
    secrets_file = harness.settings.config_dir / "secrets.env"
    secrets_file.write_text(f"TOKEN={SECRET}\n")
    harness.add_script("line", "true\n", concurrency="queue", secrets=["TOKEN"])
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    third = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    rotated = "rotated-secret-token-value"
    secrets_file.write_text(f"TOKEN={rotated}\n")

    await finish(harness, gated, first)
    await gated.wait_started(second)
    assert gated.requests[first].environment["TOKEN"] == SECRET
    assert gated.requests[second].environment["TOKEN"] == rotated
    secrets_file.write_text("")
    await finish(harness, gated, second)

    await asyncio.wait_for(harness.service.wait(third), 5)
    failed = await harness.row(third)
    assert failed.status is RunStatus.FAILED
    assert failed.exit_code == CANNOT_START_EXIT_CODE
    assert failed.started_at is not None
    assert gated.order == [first, second]
    assert run_events(harness, third) == [
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_FAILED,
    ]
    assert harness.lines()[-1] == "marten: secret(s) not found: TOKEN"


async def test_simultaneous_requests_for_an_idle_script_start_only_one_run(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    run_ids = await asyncio.gather(
        *(harness.service.start_run("solo", RunTrigger.MANUAL, {}) for _ in range(3))
    )
    statuses = [(await harness.row(run_id)).status for run_id in run_ids]
    assert sorted(statuses) == sorted([RunStatus.RUNNING, RunStatus.SKIPPED, RunStatus.SKIPPED])
    [running] = [run_id for run_id, s in zip(run_ids, statuses, strict=True) if s == "running"]
    await gated.wait_started(running)
    await finish(harness, gated, running)
    assert gated.order == [running]


async def test_result_arriving_after_the_interruption_does_not_override_it(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    async with harness.sessionmaker() as session:
        await session.execute(
            update(Run).where(Run.id == run_id).values(status=RunStatus.INTERRUPTED)
        )
        await session.commit()
    assert (await finish(harness, gated, run_id)).status is RunStatus.INTERRUPTED
    assert run_events(harness, run_id) == [EventType.RUN_STARTED, EventType.RUN_OUTPUT]


async def test_skip_requested_during_shutdown_is_refused(harness: Harness) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    gated = GatedExecutor()
    secrets = BlockingSecrets()
    secrets.release.set()
    service = RunService(
        settings=harness.settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=harness.events,
        secrets=secrets,
        inherited_environment={},
        executors={"local": gated},
    )
    first = await service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    secrets.entered.clear()
    secrets.release.clear()
    request = asyncio.create_task(service.start_run("solo", RunTrigger.MANUAL, {}))
    await asyncio.wait_for(secrets.entered.wait(), 5)

    await service.aclose()
    secrets.release.set()

    with pytest.raises(RunStartError, match="shutting down"):
        await request
    assert await harness.count_runs() == 1
    assert (await harness.row(first)).status is RunStatus.INTERRUPTED
    assert harness.of_type(EventType.RUN_SKIPPED) == []


async def test_queued_run_masks_the_secret_rotated_while_it_waited(harness: Harness) -> None:
    secrets_file = harness.settings.config_dir / "secrets.env"
    secrets_file.write_text(f"TOKEN={SECRET}\n")
    # Each run waits until the test creates "go" in the script folder, then prints the token.
    body = 'while [ ! -f go ]; do sleep 0.05; done\necho "$TOKEN"\n'
    folder = harness.add_script("line", body, concurrency="queue", secrets=["TOKEN"])
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    assert (await harness.row(second)).status is RunStatus.QUEUED
    rotated = "rotated-secret-token-value"
    secrets_file.write_text(f"TOKEN={rotated}\n")
    (folder / "go").touch()

    await asyncio.wait_for(harness.service.wait(first), 10)
    await asyncio.wait_for(harness.service.wait(second), 10)

    assert (await harness.row(second)).status is RunStatus.SUCCEEDED
    assert harness.lines() == [MASK, MASK]
    rendered = repr([event.properties for event in harness.events.events])
    for value in (SECRET, rotated):
        assert value not in rendered


# --- log files and retention ---------------------------------------------------------------


def log_lines(harness: Harness, script_id: str, run_id: int) -> list[str]:
    path = log_path(harness.settings.data_dir, script_id, run_id)
    return path.read_text().splitlines()


async def test_every_output_line_is_written_to_the_log_file_masked(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script("leaky", 'echo "token=$TOKEN"\necho "$TOKEN" >&2\n', secrets=["TOKEN"])
    await harness.registry.reload()
    run = await harness.run("leaky")
    path = log_path(harness.settings.data_dir, "leaky", run.id)
    content = path.read_text()
    assert SECRET not in content
    assert "super-secret" not in content
    lines = sorted(log_lines(harness, "leaky", run.id), key=lambda text: text[25:])
    assert [text[24:] for text in lines] == [f" err | {MASK}", f" out | token={MASK}"]
    for text in lines:
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (out|err) \| .*", text)


async def test_start_errors_are_written_to_the_log_file(harness: Harness) -> None:
    harness.add_script("nostart", "true\n")
    await harness.registry.reload()
    harness.service = with_executor(harness, FailingExecutor(RunStartError("cannot start bash")))
    run = await harness.run("nostart")
    [text] = log_lines(harness, "nostart", run.id)
    assert text.endswith(" err | marten: cannot start bash")


async def test_run_without_output_gets_an_empty_log_file(harness: Harness) -> None:
    harness.add_script("quiet", "true\n")
    await harness.registry.reload()
    run = await harness.run("quiet")
    assert log_path(harness.settings.data_dir, "quiet", run.id).read_text() == ""


async def test_live_log_follows_an_active_run_without_gaps_or_repeats(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("live", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("live", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    live = harness.service.live_log(run_id)
    assert live is not None
    path = log_path(harness.settings.data_dir, "live", run_id)
    stream = follow_log(path, live, heartbeat=5)
    batch = await anext(stream)
    assert isinstance(batch, tuple)
    [first] = batch
    assert first.endswith(f" out | run {run_id}")
    gated.release[run_id].set()
    rest = [item async for item in stream]
    assert rest == [StreamEnd.CLOSED]
    assert harness.service.live_log(run_id) is None
    assert live.broker.subscriber_count == 0
    assert log_lines(harness, "live", run_id) == [first]


async def test_skipped_runs_get_no_log_file(harness: Harness, gated: GatedExecutor) -> None:
    harness.add_script("solo", "true\n")
    await harness.registry.reload()
    first = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    assert harness.service.live_log(second) is None
    assert not run_folder(harness.settings.data_dir, "solo", second).exists()
    await finish(harness, gated, first)


async def run_ids(harness: Harness) -> list[int]:
    async with harness.sessionmaker() as session:
        return sorted((await session.scalars(select(Run.id))).all())


async def test_retention_after_each_run_keeps_the_newest_runs(harness: Harness) -> None:
    harness.add_script("daily", 'echo $RUN_ID > "$RUN_OUTPUT_DIR/id"\n', keep_runs=2)
    await harness.registry.reload()
    runs = [await harness.run("daily") for _ in range(4)]
    kept = [run.id for run in runs[-2:]]
    assert await run_ids(harness) == kept
    data_dir = harness.settings.data_dir
    for run in runs[:2]:
        assert not run_folder(data_dir, "daily", run.id).exists()
    for run_id in kept:
        assert (
            run_folder(data_dir, "daily", run_id) / "output" / "id"
        ).read_text() == f"{run_id}\n"
        assert log_path(data_dir, "daily", run_id).is_file()


async def test_skipped_runs_count_toward_retention_and_running_ones_stay(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("solo", "true\n", keep_runs=1)
    await harness.registry.reload()
    first = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    skipped = [await harness.service.start_run("solo", RunTrigger.CRON, {}) for _ in range(3)]
    # Only the newest skipped run is kept; the running one is never deleted.
    assert await run_ids(harness) == [first, skipped[-1]]
    # The run that has just ended is the newest; the skipped run goes.
    await finish(harness, gated, first)
    assert await run_ids(harness) == [first]


async def test_default_keep_runs_comes_from_the_settings(harness: Harness) -> None:
    harness.add_script("plain", "true\n")
    await harness.registry.reload()
    runs = [await harness.run("plain") for _ in range(harness.settings.keep_runs_default + 1)]
    assert await run_ids(harness) == [run.id for run in runs[1:]]


async def test_display_masker_masks_the_current_secret_values(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\nOTHER=x\n")
    harness.add_script("leaky", "true\n", secrets=["TOKEN", "GONE"])
    await harness.registry.reload()
    masker = await harness.service.display_masker("leaky")
    assert masker is not None
    # GONE is missing from secrets.env: there is no value of it to mask.
    assert masker.mask(f"value {SECRET}") == f"value {MASK}"


async def test_display_masker_is_none_when_secrets_are_not_known(harness: Harness) -> None:
    secrets = harness.settings.config_dir / "secrets.env"
    secrets.write_text("PIN=123\n")
    harness.add_script("pin", "true\n", secrets=["PIN"])
    (harness.scripts_dir / "broken").mkdir()
    (harness.scripts_dir / "broken" / "script.yaml").write_text("name: Broken\n")
    await harness.registry.reload()
    assert await harness.service.display_masker("nope") is None
    assert await harness.service.display_masker("broken") is None
    # A secret too short to mask could be shown.
    assert await harness.service.display_masker("pin") is None
    secrets.write_bytes(b"PIN=\xff\xfe\n")
    assert await harness.service.display_masker("pin") is None


class FlakyUpdates:
    """Wraps ``RunService._update_active`` to raise once for updates setting ``status``."""

    def __init__(self, service: RunService, status: RunStatus) -> None:
        self.inner = service._update_active
        self.status = status
        self.failures = 0

    async def __call__(self, run_ids: Collection[int], **values: object) -> bool:
        if values.get("status") is self.status and not self.failures:
            self.failures += 1
            raise OSError("database is locked")
        return await self.inner(run_ids, **values)


async def test_result_is_recorded_on_retry_after_a_transient_database_error(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(service_module, "FINISH_RETRY_DELAY", 0)
    harness.add_script("fine", "echo done\n")
    await harness.registry.reload()
    flaky = FlakyUpdates(harness.service, RunStatus.SUCCEEDED)
    with patch.object(harness.service, "_update_active", flaky):
        run = await harness.run("fine")
    assert flaky.failures == 1
    assert run.status is RunStatus.SUCCEEDED
    assert run.exit_code == 0
    assert harness.lines() == ["done"]
    assert (
        INTERNAL_ERROR_LINE not in log_path(harness.settings.data_dir, "fine", run.id).read_text()
    )
    types = [event.type for event in harness.events.events]
    assert types == [EventType.RUN_STARTED, EventType.RUN_OUTPUT, EventType.RUN_FINISHED]
    assert f"Recording the end of run {run.id} failed; retrying" in caplog.text


async def test_queued_run_that_cannot_be_started_fails_without_run_started(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", params=PARAMS, concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    flaky = FlakyUpdates(harness.service, RunStatus.RUNNING)
    with patch.object(harness.service, "_update_active", flaky):
        await finish(harness, gated, first)
        await asyncio.wait_for(harness.service.wait(second), 5)
    run = await harness.row(second)
    assert flaky.failures == 1
    assert run.status is RunStatus.FAILED
    assert run.exit_code == CANNOT_START_EXIT_CODE
    assert run.started_at is None
    assert second not in gated.started
    assert run_events(harness, second) == [EventType.RUN_OUTPUT, EventType.RUN_FAILED]
    assert harness.lines()[-1] == INTERNAL_ERROR_LINE


# --- secrets in use: AppError and app log masking ------------------------------------------


def holds(secrets_in_use: SecretsInUse, value: str) -> bool:
    """Whether ``value`` is currently masked as a secret in use."""
    return secrets_in_use.masker().mask(value) != value


async def test_app_errors_of_a_run_mask_its_secrets(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script("leaky", "true\n", secrets=["TOKEN"])
    await harness.registry.reload()
    in_use = SecretsInUse()
    failing = FailingExecutor(RuntimeError(f"bad token {SECRET}"))
    harness.service = with_executor(harness, failing, in_use)
    errors = RecordingDispatcher()
    handler = AppErrorHandler(errors, in_use)
    app_logger = logging.getLogger("marten")
    app_logger.addHandler(handler)
    try:
        run = await harness.run("leaky")
    finally:
        app_logger.removeHandler(handler)
    assert run.status is RunStatus.FAILED
    [error] = errors.events
    assert error.type is EventType.APP_ERROR
    assert error.exception is not None
    assert error.exception.endswith(f"RuntimeError: bad token {MASK}")
    assert SECRET not in repr(error)
    assert not holds(in_use, SECRET)


async def test_secrets_are_held_while_their_runs_are_active(harness: Harness) -> None:
    one, two, rotated = "first-script-secret", "second-script-secret", "rotated-script-secret"
    secrets_file = harness.settings.config_dir / "secrets.env"
    secrets_file.write_text(f"ONE={one}\nTWO={two}\n")
    harness.add_script("one", "true\n", secrets=["ONE"], concurrency="queue")
    harness.add_script("two", "true\n", secrets=["TWO"])
    await harness.registry.reload()
    gated = GatedExecutor()
    in_use = SecretsInUse()
    harness.service = with_executor(harness, gated, in_use)
    first = await harness.service.start_run("one", RunTrigger.MANUAL, {})
    other = await harness.service.start_run("two", RunTrigger.MANUAL, {})
    queued = await harness.service.start_run("one", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    await gated.wait_started(other)
    assert holds(in_use, one)
    assert holds(in_use, two)

    await finish(harness, gated, other)
    assert holds(in_use, one)
    assert not holds(in_use, two)

    # The queued run reads its secrets again when it starts and holds only the new value.
    secrets_file.write_text(f"ONE={rotated}\n")
    await finish(harness, gated, first)
    await gated.wait_started(queued)
    assert holds(in_use, rotated)
    assert not holds(in_use, one)

    await finish(harness, gated, queued)
    assert not in_use.masker()


async def test_skipped_and_interrupted_runs_release_their_secrets(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script("solo", "true\n", secrets=["TOKEN"])
    harness.add_script("line", "true\n", secrets=["TOKEN"], concurrency="queue")
    await harness.registry.reload()
    gated = GatedExecutor()
    in_use = SecretsInUse()
    harness.service = with_executor(harness, gated, in_use)
    solo = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    await gated.wait_started(solo)
    skipped = await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    assert (await harness.row(skipped)).status is RunStatus.SKIPPED
    await finish(harness, gated, solo)
    assert not in_use.masker()  # the skipped run did not keep the value

    running = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(running)
    await harness.service.start_run("line", RunTrigger.MANUAL, {})
    assert holds(in_use, SECRET)
    await asyncio.wait_for(harness.service.aclose(), 5)
    assert not in_use.masker()


async def test_failed_start_releases_the_secrets(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script("solo", "true\n", secrets=["TOKEN"])
    await harness.registry.reload()
    in_use = SecretsInUse()
    harness.service = with_executor(harness, GatedExecutor(), in_use)

    async def broken(*args: object, **kwargs: object) -> Run:
        raise OSError("database is gone")

    with (
        patch.object(harness.service, "_record", broken),
        pytest.raises(OSError, match="database is gone"),
    ):
        await harness.service.start_run("solo", RunTrigger.MANUAL, {})
    assert not in_use.masker()


async def test_cancelled_start_releases_the_secrets(harness: Harness) -> None:
    (harness.settings.config_dir / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    harness.add_script("solo", "true\n", secrets=["TOKEN"])
    await harness.registry.reload()
    in_use = SecretsInUse()
    harness.service = with_executor(harness, GatedExecutor(), in_use)
    entered = asyncio.Event()

    async def stuck(*args: object, **kwargs: object) -> Run:
        entered.set()
        await asyncio.Event().wait()
        raise AssertionError("not reached")

    with patch.object(harness.service, "_record", stuck):
        request = asyncio.create_task(harness.service.start_run("solo", RunTrigger.MANUAL, {}))
        await asyncio.wait_for(entered.wait(), 5)
        assert holds(in_use, SECRET)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    assert not in_use.masker()


class FailingLaterSecrets:
    """A provider that returns ``values`` until ``failing`` is set, then raises ``error``."""

    def __init__(self, values: dict[str, str], error: Exception) -> None:
        self.values = values
        self.error = error
        self.failing = False

    async def get(self, names: Collection[str]) -> dict[str, str]:
        if self.failing:
            raise self.error
        return {name: self.values[name] for name in names}


async def test_failed_refetch_keeps_the_old_secrets_until_the_run_ends(harness: Harness) -> None:
    harness.add_script("line", "true\n", secrets=["TOKEN"], concurrency="queue")
    await harness.registry.reload()
    gated = GatedExecutor()
    in_use = SecretsInUse()
    secrets = FailingLaterSecrets({"TOKEN": SECRET}, RuntimeError(f"provider broke at {SECRET}"))
    harness.service = RunService(
        settings=harness.settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=harness.events,
        secrets=secrets,
        inherited_environment={},
        executors={"local": gated},
        secrets_in_use=in_use,
    )
    errors = RecordingDispatcher()
    handler = AppErrorHandler(errors, in_use)
    app_logger = logging.getLogger("marten")
    app_logger.addHandler(handler)
    try:
        first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
        await gated.wait_started(first)
        queued = await harness.service.start_run("line", RunTrigger.MANUAL, {})
        secrets.failing = True
        await finish(harness, gated, first)
        await asyncio.wait_for(harness.service.wait(queued), 5)
    finally:
        app_logger.removeHandler(handler)
    assert (await harness.row(queued)).status is RunStatus.FAILED
    # The first run had ended: only the queued run's old hold masks the value.
    [error] = errors.events
    assert error.exception is not None
    assert error.exception.endswith(f"RuntimeError: provider broke at {MASK}")
    assert SECRET not in repr(error)
    assert not in_use.masker()


def log_text(harness: Harness, script_id: str, run_id: int) -> str:
    return log_path(harness.settings.data_dir, script_id, run_id).read_text()


async def test_stopping_a_running_run_terminates_it_and_records_it_stopped(
    harness: Harness,
) -> None:
    body = "trap 'echo got TERM; exit 0' TERM\necho started\nsleep 300 &\nwait\n"
    harness.add_script("forever", body)
    await harness.registry.reload()
    run_id = await harness.service.start_run("forever", RunTrigger.MANUAL, {})
    broker = harness.service.output(run_id)
    assert broker is not None
    queue = broker.subscribe()
    assert isinstance(await asyncio.wait_for(queue.get(), 10), OutputLine)

    assert await harness.service.stop_run(run_id) is StopResult.STOPPING
    await asyncio.wait_for(harness.service.wait(run_id), 10)

    run = await harness.row(run_id)
    assert run.status is RunStatus.STOPPED
    # As for a timeout: the status the script reported, here 0 from its TERM trap.
    assert run.exit_code == 0
    assert run.finished_at is not None
    assert run.duration_ms is not None
    # The stop line comes before the signal reaches the script.
    assert harness.lines() == ["started", STOPPED_LINE, "got TERM"]
    [stop_line] = [
        e for e in harness.of_type(EventType.RUN_OUTPUT) if e.properties["Line"] == STOPPED_LINE
    ]
    assert stop_line.level is EventLevel.WARNING
    assert run_events(harness, run_id) == [
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_OUTPUT,
        EventType.RUN_OUTPUT,
        EventType.RUN_STOPPED,
    ]
    [stopped] = harness.of_type(EventType.RUN_STOPPED)
    assert stopped.level is EventLevel.WARNING
    assert stopped.properties["DurationMs"] == run.duration_ms
    assert stopped.properties["Script"] == "forever"
    log = log_text(harness, "forever", run_id)
    assert f"err | {STOPPED_LINE}\n" in log
    assert log.index(STOPPED_LINE) < log.index("got TERM")


async def test_stopped_run_records_the_signal_that_ended_it(harness: Harness) -> None:
    harness.add_script("forever", "echo started\nsleep 300\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("forever", RunTrigger.MANUAL, {})
    broker = harness.service.output(run_id)
    assert broker is not None
    queue = broker.subscribe()
    await asyncio.wait_for(queue.get(), 10)

    await harness.service.stop_run(run_id)
    await asyncio.wait_for(harness.service.wait(run_id), 10)

    run = await harness.row(run_id)
    assert run.status is RunStatus.STOPPED
    assert run.exit_code == -15
    assert harness.of_type(EventType.RUN_FAILED) == []
    assert harness.of_type(EventType.RUN_TIMED_OUT) == []


async def test_second_stop_request_changes_nothing(harness: Harness, gated: GatedExecutor) -> None:
    harness.add_script("line", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    assert not harness.service.is_stopping(run_id)

    first, second = await asyncio.gather(
        harness.service.stop_run(run_id), harness.service.stop_run(run_id)
    )
    assert first is second is StopResult.STOPPING
    assert harness.service.is_stopping(run_id)
    await asyncio.wait_for(harness.service.wait(run_id), 5)

    assert (await harness.row(run_id)).status is RunStatus.STOPPED
    assert harness.lines() == [f"run {run_id}", STOPPED_LINE]
    assert len(harness.of_type(EventType.RUN_STOPPED)) == 1
    assert await harness.service.stop_run(run_id) is StopResult.NOT_ACTIVE
    assert not harness.service.is_stopping(run_id)


async def test_stopping_an_ended_or_unknown_run_does_nothing(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    assert (await finish(harness, gated, run_id)).status is RunStatus.SUCCEEDED

    assert await harness.service.stop_run(run_id) is StopResult.NOT_ACTIVE
    assert await harness.service.stop_run(run_id + 1000) is StopResult.NOT_ACTIVE
    assert not harness.service.is_stopping(run_id)
    assert not harness.service.is_stopping(run_id + 1000)
    assert (await harness.row(run_id)).status is RunStatus.SUCCEEDED
    assert harness.of_type(EventType.RUN_STOPPED) == []
    assert STOPPED_LINE not in log_text(harness, "line", run_id)


async def test_run_ending_on_its_own_during_the_stop_keeps_its_result(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    # The run ends before the executor sees the stop request.
    gated.release[run_id].set()
    assert await harness.service.stop_run(run_id) is StopResult.STOPPING
    await asyncio.wait_for(harness.service.wait(run_id), 5)

    run = await harness.row(run_id)
    assert run.status is RunStatus.SUCCEEDED
    assert run.exit_code == 0
    assert harness.of_type(EventType.RUN_STOPPED) == []
    assert run_events(harness, run_id)[-1] is EventType.RUN_FINISHED


async def test_stopping_a_queued_run_takes_it_out_of_the_queue(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    third = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    second_ended = harness.service._runs[second].ended

    assert await harness.service.stop_run(second) is StopResult.STOPPING
    await asyncio.wait_for(harness.service.wait(second), 5)

    stopped = await harness.row(second)
    assert stopped.status is RunStatus.STOPPED
    assert stopped.started_at is None
    assert stopped.finished_at is not None
    assert stopped.exit_code is None
    assert run_events(harness, second) == [EventType.RUN_OUTPUT, EventType.RUN_STOPPED]
    [event] = harness.of_type(EventType.RUN_STOPPED)
    assert event.properties["DurationMs"] == 0
    assert STOPPED_LINE in log_text(harness, "line", second)
    assert harness.service.live_log(second) is None
    # The third run still waits for the first one, which is running.
    assert not second_ended.done()
    assert (await harness.row(third)).status is RunStatus.QUEUED
    assert gated.order == [first]

    ended = await finish(harness, gated, first)
    await gated.wait_started(third)
    running = await harness.row(third)
    assert ended.finished_at is not None
    assert running.started_at is not None
    assert running.started_at >= ended.finished_at
    assert (await finish(harness, gated, third)).status is RunStatus.SUCCEEDED
    assert gated.order == [first, third]


async def test_stopping_the_last_queued_run_frees_the_script_after_the_running_one(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await harness.service.stop_run(second)
    await asyncio.wait_for(harness.service.wait(second), 5)

    # A new request still queues behind the running run.
    third = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    assert (await harness.row(third)).status is RunStatus.QUEUED
    await finish(harness, gated, first)
    await gated.wait_started(third)
    assert (await finish(harness, gated, third)).status is RunStatus.SUCCEEDED
    # Nothing is left waiting: the script is idle again.
    assert harness.service._last_run_ended == {}


async def test_stop_is_refused_during_shutdown(harness: Harness, gated: GatedExecutor) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    update_active = harness.service._update_active
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def paused(*args: Any, **kwargs: Any) -> bool:
        entered.set()
        await resume.wait()
        return await update_active(*args, **kwargs)

    with patch.object(harness.service, "_update_active", paused):
        closing = asyncio.create_task(harness.service.aclose())
        await asyncio.wait_for(entered.wait(), 5)
        assert await harness.service.stop_run(first) is StopResult.SHUTTING_DOWN
        assert await harness.service.stop_run(second) is StopResult.SHUTTING_DOWN
        resume.set()
        await asyncio.wait_for(closing, 5)

    for run_id in (first, second):
        assert (await harness.row(run_id)).status is RunStatus.INTERRUPTED
    assert harness.of_type(EventType.RUN_STOPPED) == []
    assert STOPPED_LINE not in harness.lines()


async def test_stopping_a_queued_run_interrupted_meanwhile_keeps_it_interrupted(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    async with harness.sessionmaker() as session:
        await session.execute(
            update(Run).where(Run.id == second).values(status=RunStatus.INTERRUPTED)
        )
        await session.commit()

    assert await harness.service.stop_run(second) is StopResult.STOPPING
    await asyncio.wait_for(harness.service.wait(second), 5)

    assert (await harness.row(second)).status is RunStatus.INTERRUPTED
    assert harness.of_type(EventType.RUN_STOPPED) == []
    assert (await finish(harness, gated, first)).status is RunStatus.SUCCEEDED


async def test_stop_between_dequeue_and_start_stops_the_started_run(
    harness: Harness, gated: GatedExecutor
) -> None:
    harness.add_script("line", "true\n", concurrency="queue")
    await harness.registry.reload()
    first = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    service = harness.service
    dequeue = service._dequeue

    async def stopped_while_dequeued(*args: Any) -> bool:
        started = await dequeue(*args)
        # Left the queue, but its process has not started yet.
        assert await service.stop_run(second) is StopResult.STOPPING
        return started

    with patch.object(service, "_dequeue", stopped_while_dequeued):
        await finish(harness, gated, first)
        await asyncio.wait_for(service.wait(second), 5)

    run = await harness.row(second)
    assert run.status is RunStatus.STOPPED
    assert run.started_at is not None
    assert run.exit_code == -15
    assert run_events(harness, second) == [
        EventType.RUN_STARTED,
        EventType.RUN_OUTPUT,
        EventType.RUN_OUTPUT,
        EventType.RUN_STOPPED,
    ]
    assert harness.lines()[-2:] == [STOPPED_LINE, f"run {second}"]
    assert STOPPED_LINE in log_text(harness, "line", second)


async def test_stop_line_that_cannot_be_written_still_stops_the_run(
    harness: Harness, gated: GatedExecutor, caplog: pytest.LogCaptureFixture
) -> None:
    harness.add_script("line", "true\n")
    await harness.registry.reload()
    run_id = await harness.service.start_run("line", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    async def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk on fire")

    with patch.object(harness.service, "_on_line", broken):
        assert await harness.service.stop_run(run_id) is StopResult.STOPPING
    await asyncio.wait_for(harness.service.wait(run_id), 5)

    assert (await harness.row(run_id)).status is RunStatus.STOPPED
    assert len(harness.of_type(EventType.RUN_STOPPED)) == 1
    assert f"Cannot write the stop line to the log of run {run_id}" in caplog.text
