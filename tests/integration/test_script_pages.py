"""Tests for the script list, script detail and run list pages under ``BASE_PATH``."""

import re
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from babel import Locale

from marten.db.models import ScheduledRun
from marten.db.types import utcnow
from marten.main import create_app
from marten.scheduler.cron import next_fire_time
from marten.web.formatting import format_timestamp
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, running, sign_in
from tests.integration.test_run_pages import PREFIX, Panel

WARSAW = ZoneInfo("Europe/Warsaw")
NIGHTLY = "30 2 * * *"


def write_script(scripts_dir: Path, script_id: str, manifest: dict[str, Any]) -> None:
    folder = scripts_dir / script_id
    folder.mkdir()
    (folder / "run.sh").write_text("echo done\n")
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest))


@pytest.fixture
def scripts_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    env.setenv("TZ", "Europe/Warsaw")
    scripts = tmp_path / "scripts"
    write_script(
        scripts,
        "backup",
        {
            "name": "Nightly <backup>",
            "description": "Copies the photos\nto the NAS.",
            "run": {"target": "local", "command": "run.sh"},
            "schedule": {"cron": NIGHTLY},
        },
    )
    write_script(
        scripts, "hello", {"name": "Hello", "run": {"target": "local", "command": "run.sh"}}
    )
    write_script(scripts, "broken", {"name": "Broken", "run": {"target": "local"}})
    return env


@pytest.fixture
async def panel(scripts_env: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client)
        await app.state.runs.aclose()


def card(html: str, script_id: str) -> str:
    """The card of one script in the script list."""
    match = re.search(
        rf'<li>\s*<article>\s*<h2 class="card-title">\s*<a href="{PREFIX}/scripts/{script_id}">'
        r".*?</article>",
        html,
        re.DOTALL,
    )
    assert match is not None, f"no card for {script_id}"
    return match.group(0)


def shown_timestamp(value: Any, language: str = "en") -> str:
    return format_timestamp(value, Locale.parse(language), WARSAW)


async def test_pages_require_authentication(scripts_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        for path in ("/", "/scripts/hello", "/runs"):
            response = await client.get(f"{PREFIX}{path}")
            assert response.status_code == 303
            assert response.headers["location"].startswith(f"{PREFIX}/login?next=")
        for path in ("/partials/scripts", "/partials/scripts/hello/runs", "/partials/runs"):
            response = await client.get(f"{PREFIX}{path}", headers={"HX-Request": "true"})
            assert response.status_code == 401
            assert response.headers["hx-redirect"] == f"{PREFIX}/login"


async def test_layout_links_live_under_the_base_path(panel: Panel) -> None:
    html = (await panel.client.get(f"{PREFIX}/")).text
    assert f'<script src="{PREFIX}/static/vendor/htmx/htmx.min.js" defer></script>' in html
    assert (
        '<meta name="htmx-config" content=\''
        '{"allowEval":false,"allowScriptTags":false,"includeIndicatorStyles":false}\'>'
    ) in html
    assert f'href="{PREFIX}/" aria-current="page">Scripts</a>' in html
    assert f'href="{PREFIX}/runs">Runs</a>' in html
    assert f'action="{PREFIX}/logout"' in html
    assert f'hx-get="{PREFIX}/partials/scripts"' in html
    hrefs = re.findall(r'(?:href|src|action|hx-get)="([^"]*)"', html)
    assert hrefs
    assert all(url.startswith(f"{PREFIX}/") for url in hrefs), hrefs
    script = await panel.client.get(f"{PREFIX}/static/vendor/htmx/htmx.min.js")
    assert script.status_code == 200
    assert 'version:"2.0.11"' in script.text


async def test_login_page_has_no_navigation(scripts_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        html = (await client.get(f"{PREFIX}/login")).text
    assert "site-nav" not in html
    assert f'action="{PREFIX}/logout"' not in html


async def test_script_list_shows_every_script(panel: Panel) -> None:
    run_id = await panel.run("hello")
    html = (await panel.client.get(f"{PREFIX}/")).text
    assert "<title>Scripts · Marten</title>" in html

    backup = card(html, "backup")
    assert "Nightly &lt;backup&gt;" in backup
    assert "Copies the photos\nto the NAS." in backup
    assert "Local" in backup
    assert "Never" in backup
    assert f"every day at 2:30\u202fAM <code>{NIGHTLY}</code>" in backup
    expected = next_fire_time(NIGHTLY, WARSAW, utcnow())
    assert expected is not None
    assert f'<time datetime="{expected.isoformat()}">{shown_timestamp(expected)}</time>' in backup
    assert "Invalid manifest" not in backup

    hello = card(html, "hello")
    assert f'<a href="{PREFIX}/runs/{run_id}" class="badge-link"><span class="status-badge' in hello
    assert "Succeeded</span></a>" in hello
    assert "Not scheduled" in hello
    assert "Manual runs only" in hello

    broken = card(html, "broken")
    assert "Invalid manifest" in broken
    assert ">broken</a>" in broken


async def test_script_list_in_polish(panel: Panel) -> None:
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = (await panel.client.get(f"{PREFIX}/")).text
    assert "<title>Skrypty · Marten</title>" in html
    expected = next_fire_time(NIGHTLY, WARSAW, utcnow())
    assert expected is not None
    assert shown_timestamp(expected, "pl") in html
    assert f"codziennie o 02:30 <code>{NIGHTLY}</code>" in html
    for text in ("Lokalnie", "Nigdy", "Nieprawidłowy manifest", "Brak harmonogramu", "Wyloguj"):
        assert text in html
    assert "Never" not in html


async def test_pending_one_time_run_is_the_next_run_when_earlier(panel: Panel) -> None:
    run_at = (utcnow() + timedelta(minutes=5)).replace(second=0, microsecond=0)
    scheduler = panel.app.state.scheduler
    await scheduler.create_one_time_run("backup", run_at, {})
    # Missed while the app was down: skipped at the next start, never the next run.
    async with panel.app.state.db_sessionmaker() as session:
        session.add(ScheduledRun(script_id="hello", run_at=run_at - timedelta(days=1)))
        await session.commit()
    await scheduler.load()
    html = (await panel.client.get(f"{PREFIX}/")).text
    assert f'<time datetime="{run_at.isoformat()}">' in card(html, "backup")
    # Overdue one-time runs are not the next run.
    assert "Not scheduled" in card(html, "hello")
    # The detail page looks up the one-time runs of its own script only.
    backup = (await panel.client.get(f"{PREFIX}/scripts/backup")).text
    assert f'<time datetime="{run_at.isoformat()}">' in backup
    hello = (await panel.client.get(f"{PREFIX}/scripts/hello")).text
    assert "Not scheduled" in hello
    assert run_at.isoformat() not in hello


async def test_script_list_fragment_is_the_list_alone(panel: Panel) -> None:
    response = await panel.client.get(f"{PREFIX}/partials/scripts", headers={"HX-Request": "true"})
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<div id="script-list"')
    assert "<html" not in response.text
    assert f'hx-get="{PREFIX}/partials/scripts"' in response.text
    assert card(response.text, "hello")


async def test_script_detail_shows_schedule_and_recent_runs(panel: Panel) -> None:
    first = await panel.run("backup")
    second = await panel.run("backup")
    other = await panel.run("hello")
    html = (await panel.client.get(f"{PREFIX}/scripts/backup")).text
    assert "<title>Nightly &lt;backup&gt; · Marten</title>" in html
    assert "Copies the photos\nto the NAS." in html
    assert f"every day at 2:30\u202fAM <code>{NIGHTLY}</code>" in html
    assert "time zone Europe/Warsaw" in html
    assert f'hx-get="{PREFIX}/partials/scripts/backup/runs"' in html
    assert html.index(f">#{second}</a>") < html.index(f">#{first}</a>")
    assert f'href="{PREFIX}/runs/{first}"' in html
    assert "Manual" in html
    assert "Succeeded" in html
    assert f">#{other}</a>" not in html
    # Every section is a card with one heading level; statuses are badges.
    assert re.findall(r'<section class="card" aria-labelledby="[^"]+">\s*<h2', html) == [
        '<section class="card" aria-labelledby="run-now-title">\n  <h2',
        '<section class="card" aria-labelledby="schedule-title">\n  <h2',
        '<section class="card" aria-labelledby="pending-runs-title">\n  <h2',
        '<section class="card" aria-labelledby="recent-runs-title">\n  <h2',
    ]
    assert "<h3" not in html
    icon = '<span class="status-icon" aria-hidden="true"></span>'
    assert f'<span class="status-badge status-succeeded">{icon}Succeeded</span>' in html


async def test_script_detail_without_schedule_or_runs(panel: Panel) -> None:
    html = (await panel.client.get(f"{PREFIX}/scripts/hello")).text
    assert "Manual runs only" in html
    assert "Not scheduled" in html
    assert "No runs yet." in html


async def test_invalid_script_detail_lists_the_errors(panel: Panel) -> None:
    html = (await panel.client.get(f"{PREFIX}/scripts/broken")).text
    assert "Invalid manifest" in html
    assert "This script cannot run until its script.yaml is fixed:" in html
    assert "<code>run.command</code>: required field is missing" in html


async def test_unknown_script_is_a_404(panel: Panel) -> None:
    assert (await panel.client.get(f"{PREFIX}/scripts/nope")).status_code == 404
    assert (await panel.client.get(f"{PREFIX}/partials/scripts/nope/runs")).status_code == 404


async def test_polling_a_removed_script_goes_back_to_the_script_list(
    panel: Panel, tmp_path: Path
) -> None:
    path = f"{PREFIX}/partials/scripts/hello/runs"
    assert (await panel.client.get(path, headers={"HX-Request": "true"})).status_code == 200
    (tmp_path / "scripts" / "hello" / "script.yaml").unlink()
    await panel.app.state.manifests.reload()
    response = await panel.client.get(path, headers={"HX-Request": "true"})
    assert response.status_code == 404
    assert response.headers["hx-redirect"] == f"{PREFIX}/"
    assert response.text == ""
    plain = await panel.client.get(path)
    assert plain.status_code == 404
    assert "hx-redirect" not in plain.headers
    assert "Not found" in plain.text


async def test_script_runs_fragment_is_the_table_alone(panel: Panel) -> None:
    run_id = await panel.run("hello")
    response = await panel.client.get(f"{PREFIX}/partials/scripts/hello/runs")
    assert response.status_code == 200
    assert response.text.lstrip().startswith('<div class="runs"')
    assert f'href="{PREFIX}/runs/{run_id}"' in response.text
    assert "<html" not in response.text


async def test_run_list_shows_runs_of_every_script(panel: Panel) -> None:
    hello = await panel.run("hello")
    backup = await panel.run("backup")
    html = (await panel.client.get(f"{PREFIX}/runs")).text
    assert "<title>Runs · Marten</title>" in html
    assert f'href="{PREFIX}/runs" aria-current="page">Runs</a>' in html
    assert html.index(f">#{backup}</a>") < html.index(f">#{hello}</a>")
    # Scripts are shown by name; the filter lists them by name too.
    assert f'<a href="{PREFIX}/scripts/hello">Hello</a>' in html
    assert html.index('<option value="hello">Hello</option>') < html.index(
        '<option value="backup">Nightly &lt;backup&gt;</option>'
    )
    assert f'hx-get="{PREFIX}/partials/runs"' in html
    # The filters are a form in a search landmark; Pico styles role="search" as a pill group.
    assert "<search>" in html
    assert 'role="search"' not in html
    # Phones show every run as a card whose cells are named by data-label.
    assert '<td data-label="Trigger">Manual</td>' in html
    fragment = await panel.client.get(f"{PREFIX}/partials/runs")
    assert fragment.status_code == 200
    assert f">#{hello}</a>" in fragment.text


async def test_run_list_in_polish(panel: Panel) -> None:
    await panel.run("hello")
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    empty_check = (await panel.client.get(f"{PREFIX}/scripts/backup")).text
    assert "Brak uruchomień." in empty_check
    html = (await panel.client.get(f"{PREFIX}/runs")).text
    assert "Ręcznie" in html
