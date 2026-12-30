"""Tests for the run detail page and its live log stream through the app."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
import yaml
from babel import Locale
from fastapi import FastAPI
from starlette.types import Message

from marten.auth.sessions import SESSION_COOKIE
from marten.db.models import RunTrigger
from marten.logs.paths import log_path
from marten.main import create_app
from marten.runner.secrets import SecretsEnvProvider
from marten.runner.service import RunService
from marten.web.formatting import format_clock
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, PEER, running, sign_in
from tests.integration.test_run_service import GatedExecutor

PREFIX = "/marten"
WARSAW = ZoneInfo("Europe/Warsaw")
LOG_LINE = re.compile(
    r'<div class="log-line( log-stderr)?">\s*'
    r'<time class="log-time" datetime="[^"]+">(\d\d:\d\d:\d\d)</time>\s*'
    r'<span class="log-text">(.*?)</span>\s*</div>'
)


@dataclass
class Panel:
    app: FastAPI
    client: httpx.AsyncClient

    @property
    def runs(self) -> RunService:
        service: RunService = self.app.state.runs
        return service

    async def run(self, script_id: str) -> int:
        """Start a run, wait for it to end and return its id."""
        run_id = await self.runs.start_run(script_id, RunTrigger.MANUAL, {})
        await asyncio.wait_for(self.runs.wait(run_id), 30)
        return run_id

    def use_gated_executor(self, executor: GatedExecutor | None = None) -> GatedExecutor:
        """Replace the app's run service with one whose runs the test starts and ends
        (with ``executor``, by default a new :class:`GatedExecutor`)."""
        executor = executor if executor is not None else GatedExecutor()
        settings = self.app.state.settings
        self.app.state.runs = RunService(
            settings=settings,
            sessionmaker=self.app.state.db_sessionmaker,
            registry=self.app.state.manifests,
            events=self.app.state.events,
            secrets=SecretsEnvProvider(settings.config_dir / "secrets.env"),
            inherited_environment={},
            executors={"local": executor},
        )
        return executor


def add_script(scripts_dir: Path, script_id: str, body: str) -> None:
    folder = scripts_dir / script_id
    folder.mkdir()
    (folder / "run.sh").write_text(body)
    manifest = {"name": script_id.title(), "run": {"target": "local", "command": "run.sh"}}
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest))


@pytest.fixture
def pages_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    env.setenv("TZ", "Europe/Warsaw")
    add_script(tmp_path / "scripts", "hello", "echo 'hello <b>world</b>'\necho oops >&2\n")
    add_script(tmp_path / "scripts", "broken", "exit 3\n")
    return env


@pytest.fixture
async def panel(pages_env: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client)
        await app.state.runs.aclose()


async def test_pages_require_authentication(pages_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        page = await client.get(f"{PREFIX}/runs/1")
        stream = await client.get(f"{PREFIX}/runs/1/log/stream")
        htmx = await client.get(f"{PREFIX}/runs/1/log/stream", headers={"HX-Request": "true"})
    assert page.status_code == 303
    assert page.headers["location"] == f"{PREFIX}/login?next=%2Fmarten%2Fruns%2F1"
    assert stream.status_code == 303
    assert htmx.status_code == 401


async def test_finished_run_page_shows_the_run_and_its_log(panel: Panel) -> None:
    run_id = await panel.run("hello")
    response = await panel.client.get(f"{PREFIX}/runs/{run_id}")
    assert response.status_code == 200
    html = response.text
    assert f"<title>Run #{run_id} · Marten</title>" in html
    assert f"<h1>Run #{run_id}</h1>" in html
    assert f'<a href="{PREFIX}/scripts/hello">Hello</a>' in html
    assert "<code>hello</code>" in html
    assert f'href="{PREFIX}/runs" aria-current="page">Runs</a>' in html
    assert "Succeeded" in html
    assert "Manual" in html
    assert "<dd>0</dd>" in html
    # Log lines: local time and text in columns, no stream marker, standard error marked.
    lines = re.findall(LOG_LINE, html)
    assert [(stderr, text) for stderr, _, text in lines] == [
        ("", "hello &lt;b&gt;world&lt;/b&gt;"),
        (" log-stderr", '<span class="visually-hidden">Error output: </span>oops'),
    ]
    assert " out | " not in html
    assert "<b>world</b>" not in html
    assert "data-stream-url" not in html
    assert "run-log.js" not in html


async def test_run_page_in_polish(panel: Panel) -> None:
    run_id = await panel.run("broken")
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert '<html lang="pl">' in html
    assert f"<title>Uruchomienie #{run_id} · Marten</title>" in html
    assert "Nieudane" in html
    assert "Ręcznie" in html
    assert "Kod wyjścia" in html
    assert "<dd>3</dd>" in html
    assert "Brak wyjścia." in html
    assert "Failed" not in html


async def test_unknown_run_is_a_translated_404(panel: Panel) -> None:
    response = await panel.client.get(f"{PREFIX}/runs/999")
    assert response.status_code == 404
    assert "<title>Not found · Marten</title>" in response.text
    assert f'href="{PREFIX}/"' in response.text
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    polish = await panel.client.get(f"{PREFIX}/runs/999")
    assert polish.status_code == 404
    assert "Nie znaleziono" in polish.text
    stream = await panel.client.get(f"{PREFIX}/runs/999/log/stream")
    assert stream.status_code == 404
    assert (await panel.client.get(f"{PREFIX}/runs/abc")).status_code == 404


async def test_finished_run_stream_sends_the_log_then_the_end(panel: Panel) -> None:
    run_id = await panel.run("hello")
    response = await panel.client.get(f"{PREFIX}/runs/{run_id}/log/stream")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    events = response.text.split("\n\n")
    assert events[-1] == ""
    log, end = events[:-1]
    data = log.split("\n")
    assert data[0] == "event: log"
    assert data[1].startswith("data: ")
    lines = json.loads(data[1].removeprefix("data: "))
    assert [line[2:] for line in lines] == [[False, "hello <b>world</b>"], [True, "oops"]]
    for time, at, _, _ in lines:
        assert time == format_clock(datetime.fromisoformat(at), Locale.parse("en"), WARSAW)
    assert len(data) == 2
    assert end == "event: end\ndata: succeeded"


async def test_skipped_run_page_explains_the_skip(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    first = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    skipped = await panel.runs.start_run("hello", RunTrigger.CRON, {})
    html = (await panel.client.get(f"{PREFIX}/runs/{skipped}")).text
    assert "Skipped" in html
    assert "Schedule" in html
    assert "This run was skipped because the script was already running." in html
    gated.release[first].set()
    await panel.runs.wait(first)


async def wait_for_subscriber(panel: Panel, run_id: int) -> None:
    live = panel.runs.live_log(run_id)
    assert live is not None
    for _ in range(500):
        if live.broker.subscriber_count:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("the stream never subscribed")


async def test_active_run_page_follows_the_log_live(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    html = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "Running" in html
    assert f'data-stream-url="{PREFIX}/runs/{run_id}/log/stream"' in html
    assert f'<script src="{PREFIX}/static/js/run-log.js" defer></script>' in html
    assert f'<a href="{PREFIX}/runs/{run_id}">Reload</a>' in html
    assert "<noscript>" in html
    script = await panel.client.get(f"{PREFIX}/static/js/run-log.js")
    assert script.status_code == 200
    assert "EventSource" in script.text

    request = asyncio.create_task(panel.client.get(f"{PREFIX}/runs/{run_id}/log/stream"))
    await wait_for_subscriber(panel, run_id)
    gated.release[run_id].set()
    response = await asyncio.wait_for(request, 10)
    log, end, rest = response.text.split("\n\n")
    assert log.startswith("event: log\ndata: ")
    assert log.endswith(f', false, "run {run_id}"]]')
    assert log.count("data: ") == 1
    assert end == "event: end\ndata: succeeded"
    assert rest == ""


async def test_client_disconnect_ends_the_stream_and_unsubscribes(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    live = panel.runs.live_log(run_id)
    assert live is not None

    received: asyncio.Queue[Message] = asyncio.Queue()
    received.put_nowait({"type": "http.request", "body": b"", "more_body": False})
    sent: list[Message] = []

    async def receive() -> Message:
        return await received.get()

    async def send(message: Message) -> None:
        sent.append(message)

    path = f"{PREFIX}/runs/{run_id}/log/stream"
    session = panel.client.cookies.get(SESSION_COOKIE)
    assert session is not None
    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"test"), (b"cookie", f"{SESSION_COOKIE}={session}".encode())],
        "client": (PEER, 40000),
        "server": ("test", 80),
    }
    request = asyncio.create_task(panel.app(scope, receive, send))
    await wait_for_subscriber(panel, run_id)
    received.put_nowait({"type": "http.disconnect"})
    await asyncio.wait_for(request, 5)

    assert live.broker.subscriber_count == 0
    assert sent[0]["status"] == 200
    gated.release[run_id].set()
    await panel.runs.wait(run_id)
    assert (await panel.client.get(f"{PREFIX}/runs/{run_id}")).status_code == 200


async def test_unreadable_log_is_reported_not_served(panel: Panel, tmp_path: Path) -> None:
    run_id = await panel.run("hello")
    path = log_path(panel.app.state.settings.data_dir, "hello", run_id)
    secret = tmp_path / "elsewhere.txt"
    secret.write_text("not for the page\n")
    path.unlink()
    path.symlink_to(secret)

    html = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "The log file cannot be read." in html
    assert "not for the page" not in html
    stream = await panel.client.get(f"{PREFIX}/runs/{run_id}/log/stream")
    assert stream.status_code == 200
    assert stream.text == "event: end\ndata: succeeded\n\n"
