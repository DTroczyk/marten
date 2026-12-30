"""Tests for the run history (filters, pages), the run page's parameters and "run again"."""

import asyncio
import html as html_lib
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import func, select

from marten.db.models import Run, RunStatus, RunTrigger
from marten.main import create_app
from marten.web import runs as runs_module
from marten.web.i18n import LANGUAGE_COOKIE
from tests.conftest import VALID_KEY
from tests.integration.test_auth import PASSWORD_HASH, running, sign_in
from tests.integration.test_run_pages import PREFIX, Panel

SECRET = "hunter2-token-value"  # noqa: S105  # a test value, not a real secret

PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title", "type": "text", "default": "untitled"},
    {"name": "count", "label": "Count", "type": "number", "default": 3},
    {"name": "dry_run", "label": "Dry run", "type": "checkbox", "default": True},
]


@dataclass
class History(Panel):
    token: str = ""
    scripts_dir: Path = Path()
    config_dir: Path = Path()

    def write_manifest(self, script_id: str, **fields: Any) -> None:
        manifest = {"name": script_id.title(), "run": {"target": "local", "command": "run.sh"}}
        (self.scripts_dir / script_id / "script.yaml").write_text(yaml.safe_dump(manifest | fields))

    async def reload(self) -> None:
        await self.app.state.manifests.reload()

    async def add_run(
        self, script_id: str, status: RunStatus, params: dict[str, Any] | None = None
    ) -> int:
        """Record a finished run without executing anything."""
        now = datetime.now(UTC)
        run = Run(
            script_id=script_id,
            trigger=RunTrigger.CRON,
            target="local",
            status=status,
            params=params or {},
            started_at=now,
            finished_at=now,
            exit_code=0,
            duration_ms=134_000,
        )
        async with self.app.state.db_sessionmaker() as session:
            session.add(run)
            await session.commit()
        return run.id

    async def load(self, run_id: int) -> Run:
        async with self.app.state.db_sessionmaker() as session:
            run: Run | None = await session.get(Run, run_id)
        assert run is not None
        return run

    async def count(self) -> int:
        async with self.app.state.db_sessionmaker() as session:
            return int((await session.execute(select(func.count()).select_from(Run))).scalar_one())

    async def rerun(self, run_id: int, token: str | None = None) -> Any:
        data = {"csrf_token": self.token if token is None else token}
        return await self.client.post(f"{PREFIX}/runs/{run_id}/rerun", data=data)


def add_script(scripts_dir: Path, script_id: str, body: str, **fields: Any) -> None:
    folder = scripts_dir / script_id
    folder.mkdir()
    (folder / "run.sh").write_text(body)
    manifest = {"name": script_id.title(), "run": {"target": "local", "command": "run.sh"}}
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest | fields))


@pytest.fixture
def history_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    env.setenv("TZ", "Europe/Warsaw")
    scripts = tmp_path / "scripts"
    add_script(scripts, "hello", "echo hello\n")
    add_script(scripts, "backup", "echo backup\n")
    add_script(scripts, "params", 'echo "$PARAM_TITLE $PARAM_COUNT"\n', params=PARAMS)
    add_script(scripts, "secret", "true\n", params=PARAMS[:1], secrets=["TOKEN"])
    (tmp_path / "config" / "secrets.env").write_text(f"TOKEN={SECRET}\n")
    return env


@pytest.fixture
async def history(history_env: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[History]:
    app = create_app()
    async with running(app) as client:
        token = await sign_in(client, prefix=PREFIX)
        yield History(app, client, token, tmp_path / "scripts", tmp_path / "config")
        await app.state.runs.aclose()


def run_ids(html: str) -> list[int]:
    return [int(match) for match in re.findall(r">#(\d+)</a>", html)]


# The run list


async def test_runs_are_filtered_by_script_and_status(history: History) -> None:
    hello_ok = await history.add_run("hello", RunStatus.SUCCEEDED)
    hello_failed = await history.add_run("hello", RunStatus.FAILED)
    backup_failed = await history.add_run("backup", RunStatus.FAILED)

    everything = (await history.client.get(f"{PREFIX}/runs")).text
    assert run_ids(everything) == [backup_failed, hello_failed, hello_ok]
    assert '<option value="" selected>' not in everything
    assert "Clear filters" not in everything

    response = await history.client.get(f"{PREFIX}/runs", params={"script": "hello"})
    assert run_ids(response.text) == [hello_failed, hello_ok]
    assert '<option value="hello" selected>Hello</option>' in response.text
    assert f'hx-get="{PREFIX}/partials/runs?script=hello"' in response.text
    assert f'<a href="{PREFIX}/runs">Clear filters</a>' in response.text

    query = {"script": "hello", "status": "failed"}
    both = await history.client.get(f"{PREFIX}/runs", params=query)
    assert run_ids(both.text) == [hello_failed]
    assert '<option value="failed" selected>Failed</option>' in both.text
    poll = f"{PREFIX}/partials/runs?script=hello&amp;status=failed"
    assert f'hx-get="{poll}"' in both.text
    fragment = await history.client.get(f"{PREFIX}/partials/runs", params=query)
    assert run_ids(fragment.text) == [hello_failed]
    assert fragment.text.lstrip().startswith('<div class="runs"')


async def test_filter_without_matches_says_so(history: History) -> None:
    await history.add_run("hello", RunStatus.SUCCEEDED)
    html = (await history.client.get(f"{PREFIX}/runs", params={"status": "timed_out"})).text
    assert "No runs match these filters." in html
    assert "No runs yet." not in html


async def test_scripts_that_are_gone_can_still_be_chosen(history: History) -> None:
    gone = await history.add_run("removed", RunStatus.SUCCEEDED)
    html = (await history.client.get(f"{PREFIX}/runs", params={"script": "removed"})).text
    assert '<option value="removed" selected>removed</option>' in html
    assert run_ids(html) == [gone]


@pytest.mark.parametrize(
    "query",
    [
        {"script": "nope", "status": "bogus", "before": "x"},
        {"script": "<script>", "status": "'\"", "before": "99999999999999999999999"},
        {"before": "1" * 5000},
        {"before": str(2**63)},
        {"before": "-1"},
    ],
)
async def test_values_that_do_not_fit_are_ignored(history: History, query: dict[str, str]) -> None:
    first = await history.add_run("hello", RunStatus.SUCCEEDED)
    for path in ("/runs", "/partials/runs"):
        response = await history.client.get(f"{PREFIX}{path}", params=query)
        assert response.status_code == 200
        assert run_ids(response.text) == [first]
        assert "<script>" not in response.text.replace('<script src="', "")


async def test_older_runs_are_paged_by_id(
    history: History, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runs_module, "RUNS_PER_PAGE", 2)
    ids = [await history.add_run("hello", RunStatus.FAILED) for _ in range(5)]
    await history.add_run("backup", RunStatus.FAILED)
    query = {"script": "hello", "status": "failed"}

    first = (await history.client.get(f"{PREFIX}/runs", params=query)).text
    assert run_ids(first) == [ids[4], ids[3]]
    older = f"{PREFIX}/runs?script=hello&amp;status=failed&amp;before={ids[3]}"
    assert f'<a href="{older}">Older runs</a>' in first
    assert "Newest runs" not in first

    second_response = await history.client.get(html_lib.unescape(older))
    second = second_response.text
    assert run_ids(second) == [ids[2], ids[1]]
    assert (
        f'hx-get="{PREFIX}/partials/runs?script=hello&amp;status=failed&amp;before={ids[3]}"'
        in (second)
    )
    newest = f"{PREFIX}/runs?script=hello&amp;status=failed"
    assert f'<a href="{newest}">Newest runs</a>' in second

    last = (await history.client.get(f"{PREFIX}/runs", params=query | {"before": str(ids[1])})).text
    assert run_ids(last) == [ids[0]]
    assert "Older runs" not in last
    beyond = (await history.client.get(f"{PREFIX}/runs", params={"before": str(ids[0])})).text
    assert "No runs match these filters." in beyond


async def test_run_list_in_polish(history: History) -> None:
    await history.add_run("hello", RunStatus.TIMED_OUT)
    history.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = (await history.client.get(f"{PREFIX}/runs", params={"status": "timed_out"})).text
    assert "Wszystkie skrypty" in html
    assert "Wszystkie statusy" in html
    assert "Filtruj" in html
    assert "Wyczyść filtry" in html
    assert '<option value="timed_out" selected>Przekroczono limit czasu</option>' in html
    assert "Harmonogram" in html
    assert "2 min i 14 sek." in html
    assert "All scripts" not in html
    empty = (await history.client.get(f"{PREFIX}/runs", params={"status": "queued"})).text
    assert "Brak uruchomień spełniających filtry." in empty


@pytest.mark.parametrize(("language", "label"), [("en", "Stopped"), ("pl", "Zatrzymane")])
async def test_stopped_runs_are_listed_and_filtered(
    history: History, language: str, label: str
) -> None:
    stopped = await history.add_run("hello", RunStatus.STOPPED)
    await history.add_run("hello", RunStatus.SUCCEEDED)
    history.client.cookies.set(LANGUAGE_COOKIE, language)
    html = (await history.client.get(f"{PREFIX}/runs", params={"status": "stopped"})).text
    assert run_ids(html) == [stopped]
    assert f'<option value="stopped" selected>{label}</option>' in html
    assert f'<span class="status-icon" aria-hidden="true"></span>{label}</span>' in html


# The run page


async def test_run_page_shows_target_and_parameters(history: History) -> None:
    run_id = await history.add_run(
        "params", RunStatus.SUCCEEDED, {"title": "<b>bold</b>", "count": 2.5, "dry_run": False}
    )
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "<dt>Target</dt>\n    <dd>Local</dd>" in html
    assert "2 min 14 sec" in html
    assert '<code class="param-value">&lt;b&gt;bold&lt;/b&gt;</code>' in html
    assert '<code class="param-value">2.5</code>' in html
    assert '<code class="param-value">false</code>' in html
    assert "<b>bold</b>" not in html
    assert f'action="{PREFIX}/runs/{run_id}/rerun"' in html
    assert "Run again with the same parameters" in html


async def test_run_without_parameters_says_so(history: History) -> None:
    run_id = await history.add_run("hello", RunStatus.SUCCEEDED, {"note": ""})
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "<em>(empty)</em>" in html
    other = await history.add_run("hello", RunStatus.SUCCEEDED)
    other_html = (await history.client.get(f"{PREFIX}/runs/{other}")).text
    assert "This run has no parameters." in other_html
    # Without parameters "run again" does not mention them.
    assert '<button type="submit">Run again</button>' in other_html
    assert "Run again with the same parameters" not in other_html


async def test_secret_values_typed_into_parameters_are_masked(history: History) -> None:
    run_id = await history.add_run("secret", RunStatus.SUCCEEDED, {"title": f"key {SECRET}!"})
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert '<code class="param-value">key ***!</code>' in html
    assert SECRET not in html


async def test_parameters_are_hidden_when_secrets_cannot_be_read(history: History) -> None:
    run_id = await history.add_run("secret", RunStatus.SUCCEEDED, {"title": f"key {SECRET}"})
    (history.config_dir / "secrets.env").write_bytes(b"TOKEN=\xff\n")
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "The parameter values are hidden" in html
    assert SECRET not in html
    assert "param-value" not in html
    gone = await history.add_run("removed", RunStatus.SUCCEEDED, {"title": "anything"})
    gone_html = (await history.client.get(f"{PREFIX}/runs/{gone}")).text
    assert "The parameter values are hidden" in gone_html
    assert "This run cannot be repeated because the script no longer exists." in gone_html
    assert "/rerun" not in gone_html


async def test_run_page_in_polish(history: History) -> None:
    run_id = await history.add_run("params", RunStatus.SUCCEEDED, {"title": "", "count": 1})
    history.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "Parametry" in html
    assert "Lokalnie" in html
    assert "(pusta)" in html
    assert "Uruchom ponownie z tymi samymi parametrami" in html


# Run again


async def test_run_again_starts_a_manual_run_with_the_same_parameters(history: History) -> None:
    params = {"title": "report", "count": 7, "dry_run": False}
    run_id = await history.add_run("params", RunStatus.FAILED, params)
    response = await history.rerun(run_id)
    assert response.status_code == 303
    location = response.headers["location"]
    match = re.fullmatch(rf"{PREFIX}/runs/(\d+)", location)
    assert match is not None, location
    new_id = int(match.group(1))
    await asyncio.wait_for(history.runs.wait(new_id), 30)
    new = await history.load(new_id)
    assert new.trigger is RunTrigger.MANUAL
    assert new.params == params
    assert new.status is RunStatus.SUCCEEDED
    page = await history.client.get(location)
    assert "report 7" in page.text


async def test_run_again_rechecks_the_values_against_the_current_manifest(
    history: History,
) -> None:
    run_id = await history.add_run(
        "params", RunStatus.SUCCEEDED, {"title": "x", "count": 3, "dry_run": True}
    )
    history.write_manifest(
        "params",
        params=[
            {"name": "title", "label": "Title", "type": "select", "options": ["a", "b"]},
            {"name": "count", "label": "Count", "type": "number", "default": 3},
            {"name": "target", "label": "Target", "type": "text", "required": True},
        ],
    )
    await history.reload()
    response = await history.rerun(run_id)
    assert response.status_code == 422
    html = response.text
    assert "The run was not started: these stored values no longer fit the script." in html
    assert "<code>dry_run</code>: the script has no such parameter any more." in html
    assert "<code>target</code>: This field is required." in html
    assert "<code>title</code>: Choose one of the options." in html
    assert f'<a href="{PREFIX}/scripts/params">Start a run with new values</a>' in html
    assert await history.count() == 1

    history.client.cookies.set(LANGUAGE_COOKIE, "pl")
    polish = (await history.rerun(run_id)).text
    assert "Nie uruchomiono: te zapisane wartości nie pasują już do skryptu." in polish
    assert "skrypt nie ma już takiego parametru." in polish


async def test_run_again_of_an_invalid_or_removed_script_is_explained(history: History) -> None:
    run_id = await history.add_run("hello", RunStatus.SUCCEEDED)
    (history.scripts_dir / "hello" / "script.yaml").write_text("name: Hello\n")
    await history.reload()
    page = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "/rerun" not in page
    response = await history.rerun(run_id)
    assert response.status_code == 409
    assert "This run cannot be repeated until the script's script.yaml is fixed." in response.text
    assert f'<a href="{PREFIX}/scripts/hello">Show the problems</a>' in response.text

    gone = await history.add_run("removed", RunStatus.SUCCEEDED)
    removed = await history.rerun(gone)
    assert removed.status_code == 409
    assert "the script no longer exists" in removed.text
    assert await history.count() == 2


async def test_run_again_that_cannot_start_is_explained(history: History) -> None:
    run_id = await history.add_run("secret", RunStatus.SUCCEEDED, {"title": "t"})
    (history.config_dir / "secrets.env").write_text("")
    response = await history.rerun(run_id)
    assert response.status_code == 409
    assert "These secrets are missing from secrets.env: TOKEN." in response.text
    assert await history.count() == 1


async def test_run_again_of_an_unknown_run_is_a_404(history: History) -> None:
    response = await history.rerun(999)
    assert response.status_code == 404
    assert "Not found" in response.text


async def test_run_again_requires_the_csrf_token(history: History) -> None:
    run_id = await history.add_run("hello", RunStatus.SUCCEEDED)
    assert (await history.rerun(run_id, token="forged")).status_code == 403  # noqa: S106
    no_token = await history.client.post(f"{PREFIX}/runs/{run_id}/rerun")
    assert no_token.status_code == 403
    assert await history.count() == 1


async def test_run_again_requires_authentication(history_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        response = await client.post(f"{PREFIX}/runs/1/rerun", data={"csrf_token": "x"})
        page = await client.get(f"{PREFIX}/runs", params={"script": "hello"})
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/login"
    assert page.status_code == 303
    assert page.headers["location"].startswith(f"{PREFIX}/login?next=")


# Ids that cannot be database ids


@pytest.mark.parametrize("run_id", [str(2**63), "1" * 5000, "0", "abc"])
async def test_ids_that_cannot_be_runs_are_a_404(history: History, run_id: str) -> None:
    page = await history.client.get(f"{PREFIX}/runs/{run_id}")
    assert page.status_code == 404
    assert "Not found" in page.text
    rerun = await history.client.post(
        f"{PREFIX}/runs/{run_id}/rerun", data={"csrf_token": history.token}
    )
    assert rerun.status_code == 404
    stream = await history.client.get(f"{PREFIX}/runs/{run_id}/log/stream")
    assert stream.status_code == 404
    assert await history.count() == 0


# Masking beyond the run page


async def test_app_secret_settings_are_masked_in_parameters(history: History) -> None:
    run_id = await history.add_run("hello", RunStatus.SUCCEEDED, {"note": f"key={VALID_KEY}"})
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert '<code class="param-value">key=***</code>' in html
    assert VALID_KEY not in html


async def test_run_without_parameters_reads_no_secrets(history: History) -> None:
    run_id = await history.add_run("secret", RunStatus.SUCCEEDED)
    (history.config_dir / "secrets.env").write_bytes(b"TOKEN=\xff\n")
    html = (await history.client.get(f"{PREFIX}/runs/{run_id}")).text
    assert "This run has no parameters." in html
    assert "The parameter values are hidden" not in html


async def test_secret_values_in_pending_one_time_runs_are_masked(history: History) -> None:
    run_at = datetime.now(UTC) + timedelta(days=1)
    scheduler = history.app.state.scheduler
    # Masked before it is shortened, so no part of the secret survives the cut.
    await scheduler.create_one_time_run("secret", run_at, {"title": f"{'x' * 30}{SECRET}"})
    html = (await history.client.get(f"{PREFIX}/scripts/secret")).text
    assert f"<code>title={'x' * 30}***</code>" in html
    assert SECRET[:6] not in html

    (history.config_dir / "secrets.env").write_bytes(b"TOKEN=\xff\n")
    hidden = (await history.client.get(f"{PREFIX}/scripts/secret")).text
    assert "The parameter values are hidden" in hidden
    assert "<code>title=" not in hidden
