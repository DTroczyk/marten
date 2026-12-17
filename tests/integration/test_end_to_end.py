"""The whole path without a browser: trigger, run, log file, event sink and retention.

The app runs with its real wiring (lifespan, database, run service, scheduler, local
executor, dispatcher); only the event sink is a test double, registered under its own name
in the sink registry like any other sink, and the scheduler's clock is moved by the test.
"""

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from pathlib import Path
from types import MappingProxyType

import httpx
import pytest
import yaml
from fastapi import FastAPI
from sqlalchemy import select

from marten import main
from marten.config import Settings, load_settings
from marten.db.models import Run, RunStatus, RunTrigger
from marten.db.types import utcnow
from marten.events import lifecycle
from marten.events.model import APPLICATION, Event, EventLevel, EventType
from marten.events.sinks import SINK_TYPES, SinkType
from marten.logs.paths import log_path, run_folder
from marten.main import create_app
from marten.masking import MASK
from marten.scheduler.service import Scheduler
from tests.event_fakes import FakeSink
from tests.integration.test_auth import (
    PASSWORD_HASH,
    WRONG_PASSWORD,
    running,
    sign_in,
    submit_password,
)
from tests.integration.test_scheduler import FakeClock

SCRIPT = "report"
TOKEN = "e2e-secret-token-value"  # noqa: S105  # a test value, not a real secret
LOG_LINE_RE = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (out|err) \| (.*)$")
COMMON_PROPERTIES = {"Application", "Script", "RunId", "Trigger", "Target"}
SCRIPT_BODY = """\
echo "hello $PARAM_WHO"
echo "token $E2E_TOKEN"
echo "warning from $RUN_TRIGGER" >&2
if [ "$PARAM_FAIL" = "true" ]; then exit 3; fi
"""


@dataclass
class EndToEnd:
    app: FastAPI
    client: httpx.AsyncClient
    sink: FakeSink
    clock: FakeClock
    csrf_token: str

    @property
    def settings(self) -> Settings:
        settings: Settings = self.app.state.settings
        return settings

    async def submit_run(self, **params: str) -> int:
        """Start a manual run through the run form and return its id."""
        data = {"csrf_token": self.csrf_token, **{f"param.{k}": v for k, v in params.items()}}
        response = await self.client.post(f"/scripts/{SCRIPT}/run", data=data)
        assert response.status_code == 303
        match = re.fullmatch(r"/runs/(\d+)", response.headers["location"])
        assert match is not None, response.headers["location"]
        return int(match.group(1))

    async def wait_run(self, run_id: int) -> Run:
        await asyncio.wait_for(self.app.state.runs.wait(run_id), 30)
        run = await self.row(run_id)
        assert run is not None
        return run

    async def row(self, run_id: int) -> Run | None:
        async with self.app.state.db_sessionmaker() as session:
            run: Run | None = await session.get(Run, run_id)
            return run

    async def run_ids(self) -> list[int]:
        async with self.app.state.db_sessionmaker() as session:
            return list(await session.scalars(select(Run.id).order_by(Run.id)))

    def log_lines(self, run_id: int) -> list[tuple[str, str]]:
        """The stream and text of every line of a run's log file, timestamps checked."""
        text = log_path(self.settings.data_dir, SCRIPT, run_id).read_text()
        lines = []
        for line in text.splitlines():
            match = LOG_LINE_RE.fullmatch(line)
            assert match is not None, line
            lines.append((match.group(1), match.group(2)))
        return lines

    def run_events(self, run_id: int) -> list[Event]:
        return [event for event in self.sink.events if event.properties.get("RunId") == run_id]


async def delivered(sink: FakeSink, matches: Callable[[Event], bool]) -> Event:
    """Wait until the sink has received an event that ``matches`` and return the first one.

    The dispatcher sends a batch every second, so this takes a second or two.
    """
    async with asyncio.timeout(10):
        while True:
            sink.delivered.clear()
            for event in sink.events:
                if matches(event):
                    return event
            await sink.delivered.wait()


@pytest.fixture
def sink(monkeypatch: pytest.MonkeyPatch) -> FakeSink:
    """A fake sink registered as ``fake`` next to the real sinks."""
    fake = FakeSink("fake")
    registry = MappingProxyType(
        {**SINK_TYPES, "fake": SinkType(required_settings=(), create=lambda _: fake)}
    )
    # The settings validate EVENT_SINKS against the registry, the lifecycle creates from it.
    monkeypatch.setattr("marten.config.SINK_TYPES", registry)
    monkeypatch.setattr(lifecycle, "SINK_TYPES", registry)
    return fake


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
    """The app's scheduler runs on this clock; the runs themselves use the real time."""
    fake = FakeClock(utcnow().replace(second=30, microsecond=0))
    monkeypatch.setattr(main, "Scheduler", partial(Scheduler, clock=fake))
    return fake


@pytest.fixture
def e2e_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("EVENT_SINKS", "fake")
    (tmp_path / "config" / "secrets.env").write_text(f"E2E_TOKEN={TOKEN}\n")
    folder = tmp_path / "scripts" / SCRIPT
    folder.mkdir()
    (folder / "run.sh").write_text(SCRIPT_BODY)
    manifest = {
        "name": "Report",
        "run": {"target": "local", "command": "run.sh"},
        "params": [
            {"name": "who", "label": "Who", "type": "text", "default": "cron"},
            {"name": "fail", "label": "Fail", "type": "checkbox"},
        ],
        "schedule": {"cron": "* * * * *"},
        "secrets": ["E2E_TOKEN"],
        "keep_runs": 2,
    }
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest))
    return env


@pytest.fixture
async def e2e(
    e2e_env: pytest.MonkeyPatch, sink: FakeSink, clock: FakeClock
) -> AsyncIterator[EndToEnd]:
    app = create_app(load_settings())
    async with running(app) as client:
        failed = await submit_password(client, password=WRONG_PASSWORD)
        assert failed.status_code == 401
        csrf_token = await sign_in(client)
        yield EndToEnd(app, client, sink, clock, csrf_token)
    # Leaving the lifespan flushed the dispatcher and closed the sink.
    assert sink.closed


async def test_trigger_run_log_events_and_retention(e2e: EndToEnd) -> None:
    # 1. A manual run through the run form.
    manual_id = await e2e.submit_run(who="e2e")
    manual = await e2e.wait_run(manual_id)
    assert manual.status is RunStatus.SUCCEEDED
    assert manual.trigger is RunTrigger.MANUAL
    assert manual.exit_code == 0
    assert manual.params == {"who": "e2e", "fail": False}
    assert sorted(e2e.log_lines(manual_id)) == [
        ("err", "warning from manual"),
        ("out", "hello e2e"),
        ("out", f"token {MASK}"),
    ]
    page = await e2e.client.get(f"/runs/{manual_id}")
    assert page.status_code == 200
    assert "hello e2e" in page.text
    assert TOKEN not in page.text

    # 2. A cron run, started by the app's scheduler when its clock reaches the next minute.
    await e2e.clock.advance(timedelta(seconds=30))
    started = await delivered(e2e.sink, lambda e: e.properties.get("Trigger") == "cron")
    cron_id = started.properties["RunId"]
    assert isinstance(cron_id, int)
    cron = await e2e.wait_run(cron_id)
    assert cron.status is RunStatus.SUCCEEDED
    assert cron.trigger is RunTrigger.CRON
    assert ("out", "hello cron") in e2e.log_lines(cron_id)

    # 3. A failing run: its exit code is recorded, and retention removes the oldest run.
    failed_id = await e2e.submit_run(who="e2e", fail="true")
    failed = await e2e.wait_run(failed_id)
    assert failed.status is RunStatus.FAILED
    assert failed.exit_code == 3
    assert await e2e.run_ids() == [cron_id, failed_id]
    assert not run_folder(e2e.settings.data_dir, SCRIPT, manual_id).exists()
    assert log_path(e2e.settings.data_dir, SCRIPT, cron_id).is_file()
    assert log_path(e2e.settings.data_dir, SCRIPT, failed_id).is_file()
    gone = await e2e.client.get(f"/runs/{manual_id}")
    assert gone.status_code == 404

    # 4. Every event reached the sink, in order, with the contract's names and properties.
    await delivered(e2e.sink, lambda e: e.type is EventType.RUN_FAILED)
    assert_run_events(e2e.run_events(manual_id), "manual", EventType.RUN_FINISHED)
    assert_run_events(e2e.run_events(cron_id), "cron", EventType.RUN_FINISHED)
    assert_run_events(e2e.run_events(failed_id), "manual", EventType.RUN_FAILED)
    failed_event = e2e.run_events(failed_id)[-1]
    assert failed_event.level is EventLevel.ERROR
    assert failed_event.properties["ExitCode"] == 3
    login_failed = [e for e in e2e.sink.events if e.type is EventType.LOGIN_FAILED]
    assert len(login_failed) == 1
    assert login_failed[0].level is EventLevel.WARNING
    assert all(TOKEN not in repr(event) for event in e2e.sink.events)


def assert_run_events(events: list[Event], trigger: str, last: EventType) -> None:
    """Started, three output lines (stderr as a warning), then ``last``; common properties."""
    types = [event.type for event in events]
    assert types == [EventType.RUN_STARTED, *[EventType.RUN_OUTPUT] * 3, last]
    for event in events:
        assert event.properties.keys() >= COMMON_PROPERTIES
        assert event.properties["Application"] == APPLICATION
        assert event.properties["Script"] == SCRIPT
        assert event.properties["Trigger"] == trigger
        assert event.properties["Target"] == "local"
    output = {str(e.properties["Line"]): e.level for e in events if e.type is EventType.RUN_OUTPUT}
    assert output[f"warning from {trigger}"] is EventLevel.WARNING
    assert output[f"token {MASK}"] is EventLevel.INFORMATION
    assert events[0].message_template == "Run {RunId} of {Script} started by {Trigger}"
