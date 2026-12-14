"""Tests for the run service: recording runs, events, masking, startup and shutdown."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from marten import main
from marten.config import Settings, load_settings
from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.db.models import Run, RunStatus, RunTrigger
from marten.events.model import Event, EventLevel, EventType
from marten.main import create_app
from marten.manifest import ManifestRegistry
from marten.masking import MASK
from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest, ExecutionResult, Executor, LineCallback
from marten.runner.local import LocalExecutor
from marten.runner.output import OutputLine, StreamEnd
from marten.runner.secrets import SecretsEnvProvider
from marten.runner.service import CANNOT_START_EXIT_CODE, RunService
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
    yield Harness(service, events, sessionmaker, registry, settings, settings.scripts_dir)
    await service.aclose()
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


def with_executor(harness: Harness, executor: Executor) -> RunService:
    return RunService(
        settings=harness.settings,
        sessionmaker=harness.sessionmaker,
        registry=harness.registry,
        events=harness.events,
        secrets=SecretsEnvProvider(harness.settings.config_dir / "secrets.env"),
        inherited_environment={},
        executors={"local": executor},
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
    harness.service = with_executor(harness, FailingExecutor(RuntimeError("bug")))
    run = await harness.run("buggy")
    assert run.status is RunStatus.FAILED
    assert run.exit_code is None
    assert run.finished_at is not None
    assert "Run 1 of buggy failed in the runner" in caplog.text
    assert any(record.exc_info for record in caplog.records if record.levelname == "ERROR")
    assert harness.of_type(EventType.RUN_FAILED) == []


async def test_app_lifespan_provides_the_run_service_and_protects_the_process(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    monkeypatch.setattr(main, "make_process_undumpable", lambda: calls.append("undumpable"))
    app = create_app(settings)
    async with app.router.lifespan_context(app):
        assert isinstance(app.state.runs, RunService)
    assert calls == ["undumpable"]


class BlockingSecrets:
    """A provider that waits until released, to start a run across a shutdown."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def get(self, names: Collection[str]) -> dict[str, str]:
        self.entered.set()
        await self.release.wait()
        return {}


async def test_run_requested_during_shutdown_is_interrupted(harness: Harness) -> None:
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
    async with harness.sessionmaker() as session:
        [run] = (await session.scalars(select(Run))).all()
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None
    assert harness.events.events == []
