"""Tests for stopping runs from the panel (ADR 0011): the stop route and its buttons."""

import asyncio
import html as html_lib
import re
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
import yaml

from marten.db.models import Run, RunStatus, RunTrigger
from marten.logs.paths import log_path
from marten.main import create_app
from marten.runner.executor import ExecutionRequest, ExecutionResult, LineCallback
from marten.runner.service import STOPPED_LINE
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, csrf_token_in, running, sign_in
from tests.integration.test_run_pages import PREFIX, Panel, add_script
from tests.integration.test_run_service import GatedExecutor

HTMX = {"HX-Request": "true"}


class StubbornExecutor(GatedExecutor):
    """Like :class:`GatedExecutor`, but a stop request does not end a run: it ends only when
    the test releases it, as stopped if a stop was requested. The run stays "stopping"
    meanwhile."""

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        run_id = int(request.environment["RUN_ID"])
        self.order.append(run_id)
        self.requests[run_id] = request
        self.started[run_id].set()
        await on_line("stdout", f"run {run_id}")
        await self.release[run_id].wait()
        stopped = request.stop.is_set()
        return ExecutionResult(exit_code=-15 if stopped else 0, stopped=stopped)


class SlowShutdownExecutor(GatedExecutor):
    """Like :class:`GatedExecutor`, but a run cancelled by the shutdown ends only once the
    test sets ``shutdown_gate``, so the run stays active while the shutdown is in progress."""

    def __init__(self) -> None:
        super().__init__()
        self.cancelled = asyncio.Event()
        self.shutdown_gate = asyncio.Event()

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        try:
            return await super().run(request, on_line)
        except asyncio.CancelledError:
            self.cancelled.set()
            await self.shutdown_gate.wait()
            raise


def stop_path(run_id: int | str) -> str:
    return f"{PREFIX}/runs/{run_id}/stop"


def stop_forms(html: str) -> list[str]:
    """The stop forms of a page, as HTML."""
    return re.findall(r'<form method="post" action="[^"]+/stop".*?</form>', html, re.DOTALL)


async def token(panel: Panel) -> str:
    return csrf_token_in((await panel.client.get(f"{PREFIX}/runs")).text)


async def stop(panel: Panel, run_id: int | str, *, htmx: bool = False) -> httpx.Response:
    """Post the stop form of a run as the browser or as htmx (token in the header) would."""
    csrf = await token(panel)
    if htmx:
        return await panel.client.post(stop_path(run_id), headers=HTMX | {"X-CSRF-Token": csrf})
    return await panel.client.post(stop_path(run_id), data={"csrf_token": csrf})


async def load(panel: Panel, run_id: int) -> Run:
    async with panel.app.state.db_sessionmaker() as session:
        run: Run | None = await session.get(Run, run_id)
    assert run is not None
    return run


@pytest.fixture
def stop_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    add_script(tmp_path / "scripts", "hello", "true\n")
    # A script whose runs wait for each other instead of being skipped.
    add_script(tmp_path / "scripts", "queue", "true\n")
    manifest_path = tmp_path / "scripts" / "queue" / "script.yaml"
    manifest = yaml.safe_load(manifest_path.read_text())
    manifest_path.write_text(yaml.safe_dump(manifest | {"concurrency": "queue"}))
    return env


@pytest.fixture
async def panel(stop_env: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client)
        await app.state.runs.aclose()


async def test_stop_requires_authentication(stop_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        form = await client.post(stop_path(1), data={"csrf_token": "x"})
        htmx = await client.post(stop_path(1), headers=HTMX)
    assert form.status_code == 303
    assert form.headers["location"] == f"{PREFIX}/login"
    assert htmx.status_code == 401
    assert htmx.headers["hx-redirect"] == f"{PREFIX}/login"


async def test_stop_requires_the_csrf_token(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    missing = await panel.client.post(stop_path(run_id), data={})
    wrong = await panel.client.post(stop_path(run_id), data={"csrf_token": "not the token"})
    htmx = await panel.client.post(stop_path(run_id), headers=HTMX | {"X-CSRF-Token": "nope"})
    assert [missing.status_code, wrong.status_code, htmx.status_code] == [403, 403, 403]
    assert not panel.runs.is_stopping(run_id)
    assert (await load(panel, run_id)).status is RunStatus.RUNNING

    gated.release[run_id].set()
    await panel.runs.wait(run_id)
    assert (await load(panel, run_id)).status is RunStatus.SUCCEEDED


async def test_running_run_page_has_a_stop_button(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    html = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    [form] = stop_forms(html)
    assert f'action="{stop_path(run_id)}" hx-post="{stop_path(run_id)}"' in form
    assert 'hx-confirm="Stop this run?"' in form
    assert f'name="csrf_token" value="{csrf_token_in(html)}"' in form
    assert ">Stop</button>" in form
    assert "Stopping" not in html
    assert "<script>" not in form

    gated.release[run_id].set()
    await panel.runs.wait(run_id)
    finished = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert stop_forms(finished) == []


async def test_stopping_a_running_run_from_its_page(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    response = await stop(panel, run_id)
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/runs/{run_id}"
    await asyncio.wait_for(panel.runs.wait(run_id), 5)

    run = await load(panel, run_id)
    assert run.status is RunStatus.STOPPED
    assert run.exit_code == -15
    html = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert '<span class="status-badge status-stopped">' in html
    assert "Stopped" in html
    assert html_lib.escape(STOPPED_LINE) in html
    assert stop_forms(html) == []
    assert "Stopping" not in html
    assert gated.order == [run_id]


async def test_stopping_a_queued_run_takes_it_out_of_the_queue(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    first = await panel.runs.start_run("queue", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    second = await panel.runs.start_run("queue", RunTrigger.MANUAL, {})

    # The script page offers to stop both; the queued run is taken out of the queue.
    script = (await panel.client.get(f"{PREFIX}/scripts/queue")).text
    forms = stop_forms(script)
    assert len(forms) == 2
    [queued] = [form for form in forms if stop_path(second) in form]
    assert 'hx-confirm="Stop this run?"' in queued
    assert f'aria-label="Stop run #{second}"' in queued
    [running_form] = [form for form in forms if stop_path(first) in form]
    assert 'hx-confirm="Stop this run?"' in running_form
    page = (await panel.client.get(f"{PREFIX}/runs/{second}")).text
    assert 'hx-confirm="Stop this run?"' in page

    response = await stop(panel, second)
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/runs/{second}"
    await asyncio.wait_for(panel.runs.wait(second), 5)
    stopped = await load(panel, second)
    assert stopped.status is RunStatus.STOPPED
    assert stopped.started_at is None

    gated.release[first].set()
    await panel.runs.wait(first)
    assert (await load(panel, first)).status is RunStatus.SUCCEEDED
    assert gated.order == [first]
    assert stop_forms((await panel.client.get(f"{PREFIX}/scripts/queue")).text) == []


async def test_stopping_is_shown_until_the_run_ends(panel: Panel) -> None:
    stubborn = panel.use_gated_executor(StubbornExecutor())
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await stubborn.wait_started(run_id)

    response = await stop(panel, run_id, htmx=True)
    assert response.status_code == 204
    assert response.headers["hx-refresh"] == "true"
    assert response.content == b""
    assert panel.runs.is_stopping(run_id)

    page = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "Stopping…" in page
    assert stop_forms(page) == []
    # Still live: the page reloads when the run has ended.
    assert "data-stream-url" in page
    fragment = (await panel.client.get(f"{PREFIX}/partials/scripts/hello/runs")).text
    assert "Stopping…" in fragment
    assert stop_forms(fragment) == []
    # A second request changes nothing.
    assert (await stop(panel, run_id)).status_code == 303

    stubborn.release[run_id].set()
    await asyncio.wait_for(panel.runs.wait(run_id), 5)
    assert (await load(panel, run_id)).status is RunStatus.STOPPED
    ended = (await panel.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "Stopping" not in ended
    assert "status-stopped" in ended
    log = log_path(panel.app.state.settings.data_dir, "hello", run_id).read_text()
    assert log.count(STOPPED_LINE) == 1


async def test_stopping_a_finished_or_unknown_run(panel: Panel) -> None:
    run_id = await panel.run("hello")

    form = await stop(panel, run_id)
    assert form.status_code == 303
    assert form.headers["location"] == f"{PREFIX}/runs/{run_id}"
    htmx = await stop(panel, run_id, htmx=True)
    assert htmx.status_code == 409
    assert htmx.headers["hx-refresh"] == "true"
    assert (await load(panel, run_id)).status is RunStatus.SUCCEEDED
    log = log_path(panel.app.state.settings.data_dir, "hello", run_id).read_text()
    assert STOPPED_LINE not in log

    unknown = await stop(panel, 999)
    assert unknown.status_code == 404
    assert "<title>Not found · Marten</title>" in unknown.text
    unknown_htmx = await stop(panel, 999, htmx=True)
    assert unknown_htmx.status_code == 404
    assert unknown_htmx.headers["hx-refresh"] == "true"
    assert (await stop(panel, "abc")).status_code == 404


async def test_stop_is_refused_during_shutdown(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)
    csrf = await token(panel)
    await panel.runs.aclose()

    form = await panel.client.post(stop_path(run_id), data={"csrf_token": csrf})
    assert form.status_code == 503
    assert "The run was not stopped because Marten is shutting down" in form.text
    assert stop_forms(form.text) == []
    htmx = await panel.client.post(stop_path(run_id), headers=HTMX | {"X-CSRF-Token": csrf})
    assert htmx.status_code == 503
    assert htmx.headers["hx-refresh"] == "true"
    assert (await load(panel, run_id)).status is RunStatus.INTERRUPTED


async def test_stop_refused_while_shutting_down_does_not_follow_the_log(panel: Panel) -> None:
    slow = SlowShutdownExecutor()
    panel.use_gated_executor(slow)
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await slow.wait_started(run_id)
    csrf = await token(panel)
    closing = asyncio.create_task(panel.runs.aclose())
    await asyncio.wait_for(slow.cancelled.wait(), 5)
    assert panel.runs.live_log(run_id) is not None

    # The answer to a POST must not follow the live log, which reloads the page when the
    # run ends (the browser would offer to send the stop again).
    form = await panel.client.post(stop_path(run_id), data={"csrf_token": csrf})
    assert form.status_code == 503
    assert "The run was not stopped because Marten is shutting down" in form.text
    assert "run-log.js" not in form.text
    assert "data-stream-url" not in form.text
    assert stop_forms(form.text) == []

    slow.shutdown_gate.set()
    await asyncio.wait_for(closing, 5)
    assert (await load(panel, run_id)).status is RunStatus.INTERRUPTED


async def test_run_list_has_no_stop_buttons(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    run_id = await panel.runs.start_run("hello", RunTrigger.MANUAL, {})
    await gated.wait_started(run_id)

    assert stop_forms((await panel.client.get(f"{PREFIX}/runs")).text) == []
    assert len(stop_forms((await panel.client.get(f"{PREFIX}/scripts/hello")).text)) == 1

    gated.release[run_id].set()
    await panel.runs.wait(run_id)


async def test_stopping_in_polish(panel: Panel) -> None:
    stubborn = panel.use_gated_executor(StubbornExecutor())
    first = await panel.runs.start_run("queue", RunTrigger.MANUAL, {})
    await stubborn.wait_started(first)
    second = await panel.runs.start_run("queue", RunTrigger.MANUAL, {})
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")

    page = (await panel.client.get(f"{PREFIX}/runs/{first}")).text
    [form] = stop_forms(page)
    assert 'hx-confirm="Zatrzymać to uruchomienie?"' in form
    assert ">Zatrzymaj</button>" in form
    script = (await panel.client.get(f"{PREFIX}/scripts/queue")).text
    assert 'hx-confirm="Zatrzymać to uruchomienie?"' in script
    assert f'aria-label="Zatrzymaj uruchomienie #{second}"' in script

    assert (await stop(panel, first)).status_code == 303
    stopping = (await panel.client.get(f"{PREFIX}/runs/{first}")).text
    assert "Zatrzymywanie…" in stopping
    assert "Stopping" not in stopping

    stubborn.release[first].set()
    await asyncio.wait_for(panel.runs.wait(first), 5)
    stopped = (await panel.client.get(f"{PREFIX}/runs/{first}")).text
    assert "Zatrzymane" in stopped

    csrf = await token(panel)
    await panel.runs.aclose()
    refused = await panel.client.post(stop_path(second), data={"csrf_token": csrf})
    assert refused.status_code == 503
    assert "Uruchomienie nie zostało zatrzymane" in refused.text
