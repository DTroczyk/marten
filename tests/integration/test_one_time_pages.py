"""Tests for the one-time run form and list on the script detail page under ``BASE_PATH``."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
import yaml
from sqlalchemy import select, update

from marten.db.models import ScheduledRun, ScheduledRunStatus
from marten.db.types import utcnow
from marten.main import create_app
from marten.scheduler.service import MISSED_REASON, ScheduleError, ScheduleErrorKind, Scheduler
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, csrf_token_in, running, sign_in
from tests.integration.test_run_pages import PREFIX, Panel

WARSAW = ZoneInfo("Europe/Warsaw")
PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title", "type": "text", "default": "untitled"},
    {"name": "links", "label": "Links", "type": "textarea", "required": True},
]


def write_script(scripts_dir: Path, script_id: str, extra: dict[str, Any]) -> None:
    folder = scripts_dir / script_id
    folder.mkdir()
    (folder / "run.sh").write_text("echo done\n")
    manifest = {"name": script_id.title(), "run": {"target": "local", "command": "run.sh"}}
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest | extra))


@pytest.fixture
def pages_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    env.setenv("TZ", "Europe/Warsaw")
    scripts = tmp_path / "scripts"
    write_script(scripts, "params", {"params": PARAMS})
    write_script(scripts, "plain", {})
    (scripts / "broken").mkdir()
    (scripts / "broken" / "script.yaml").write_text("name: Broken\n")
    return env


@pytest.fixture
async def panel(pages_env: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client)
        await app.state.runs.aclose()


def scheduler_of(panel: Panel) -> Scheduler:
    scheduler: Scheduler = panel.app.state.scheduler
    return scheduler


def tomorrow_at(hour: int, minute: int) -> datetime:
    """A local time tomorrow in Warsaw, as an aware datetime."""
    day = (utcnow().astimezone(WARSAW) + timedelta(days=1)).date()
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=WARSAW)


async def detail(panel: Panel, script_id: str) -> str:
    response = await panel.client.get(f"{PREFIX}/scripts/{script_id}")
    assert response.status_code == 200
    return response.text


async def schedule(panel: Panel, script_id: str, date: str, time: str, **params: str) -> Any:
    token = csrf_token_in(await detail(panel, "plain"))
    data = {"csrf_token": token, "run_date": date, "run_time": time}
    data |= {f"param.{name}": value for name, value in params.items()}
    return await panel.client.post(f"{PREFIX}/scripts/{script_id}/one-time-runs", data=data)


async def cancel(panel: Panel, script_id: str, scheduled_run_id: int | str) -> Any:
    token = csrf_token_in(await detail(panel, "plain"))
    url = f"{PREFIX}/scripts/{script_id}/one-time-runs/{scheduled_run_id}/cancel"
    return await panel.client.post(url, data={"csrf_token": token})


async def rows(panel: Panel) -> list[ScheduledRun]:
    async with panel.app.state.db_sessionmaker() as session:
        return list((await session.scalars(select(ScheduledRun).order_by(ScheduledRun.id))).all())


async def test_detail_page_has_the_one_time_run_form(panel: Panel) -> None:
    html = await detail(panel, "params")
    assert f'action="{PREFIX}/scripts/params/one-time-runs" class="run-form">' in html
    assert '<input type="date" id="once-date" name="run_date" required value="">' in html
    assert 'id="once-time" name="run_time" required' in html
    assert "Time zone Europe/Warsaw." in html
    # The parameter fields of both forms have their own ids.
    assert 'id="param-title" name="param.title"' in html
    assert 'id="once-param-title" name="param.title"' in html
    assert ">Schedule the run</button>" in html
    assert "No one-time runs are scheduled." in html


async def test_invalid_script_has_no_one_time_form(panel: Panel) -> None:
    html = await detail(panel, "broken")
    assert 'name="run_date"' not in html
    assert "Pending one-time runs" in html


async def test_scheduling_a_run_lists_it_and_makes_it_the_next_run(panel: Panel) -> None:
    run_at = tomorrow_at(14, 30)
    response = await schedule(
        panel, "params", run_at.date().isoformat(), "14:30", links="https://a", title="Hi"
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/scripts/params"
    [row] = await rows(panel)
    assert row.status is ScheduledRunStatus.PENDING
    assert row.run_at == run_at.astimezone(UTC)
    assert row.params == {"title": "Hi", "links": "https://a"}
    assert scheduler_of(panel).next_run("params") == run_at
    html = await detail(panel, "params")
    assert f'<time datetime="{run_at.astimezone(UTC).isoformat()}">' in html
    assert "<code>links=https://a</code>, <code>title=Hi</code>" in html
    cancel_url = f"{PREFIX}/scripts/params/one-time-runs/{row.id}/cancel"
    assert f'<form method="post" action="{cancel_url}" class="inline-form">' in html
    script_list = (await panel.client.get(f"{PREFIX}/")).text
    assert f'<time datetime="{run_at.astimezone(UTC).isoformat()}">' in script_list


async def test_past_time_is_refused_next_to_the_time(panel: Panel) -> None:
    yesterday = (utcnow().astimezone(WARSAW) - timedelta(days=1)).date().isoformat()
    response = await schedule(panel, "plain", yesterday, "10:00")
    assert response.status_code == 422
    assert "The run was not scheduled. Check the fields below." in response.text
    assert '<small id="once-time-error" class="error">Choose a time in the future.</small>' in (
        response.text
    )
    assert 'aria-invalid="true"' in response.text
    assert f'value="{yesterday}"' in response.text
    assert await rows(panel) == []


@pytest.mark.parametrize(
    ("date", "time", "date_error", "time_error"),
    [
        ("", "", "This field is required.", "This field is required."),
        ("2026-02-30", "10:00", "Enter a date, for example 2026-12-24.", None),
        ("24.12.2026", "25:00", "Enter a date, for example 2026-12-24.", "Enter a time"),
        ("2030-01-01", "noon", None, "Enter a time, for example 14:30."),
    ],
)
async def test_invalid_date_or_time_is_explained(
    panel: Panel, date: str, time: str, date_error: str | None, time_error: str | None
) -> None:
    response = await schedule(panel, "plain", date, time)
    assert response.status_code == 422
    html = response.text
    if date_error:
        assert f'<small id="once-date-error" class="error">{date_error}' in html
    else:
        assert "once-date-error" not in html
    if time_error:
        assert f'<small id="once-time-error" class="error">{time_error}' in html
    else:
        assert "once-time-error" not in html
    assert await rows(panel) == []


async def test_invalid_parameters_show_errors_on_the_one_time_form_only(panel: Panel) -> None:
    run_at = tomorrow_at(9, 0)
    response = await schedule(panel, "params", run_at.date().isoformat(), "", title="kept")
    assert response.status_code == 422
    html = response.text
    assert (
        '<small id="once-param-links-error" class="error">This field is required.</small>' in html
    )
    assert '<small id="once-time-error" class="error">This field is required.</small>' in html
    assert 'id="once-param-title" name="param.title" maxlength="32768" value="kept"' in html
    # The run form keeps its defaults and shows no errors.
    assert "param-links-error" not in html.replace("once-param-links-error", "")
    assert 'id="param-title" name="param.title" maxlength="32768" value="untitled"' in html
    assert await rows(panel) == []


async def test_unknown_parameter_is_explained_above_the_form(panel: Panel) -> None:
    run_at = tomorrow_at(9, 0)
    response = await schedule(panel, "plain", run_at.date().isoformat(), "09:00", gone="x")
    assert response.status_code == 422
    assert "The script has no parameters named gone any more." in response.text


async def test_invalid_or_unknown_script_cannot_be_scheduled(panel: Panel) -> None:
    run_at = tomorrow_at(9, 0)
    response = await schedule(panel, "broken", run_at.date().isoformat(), "09:00")
    assert response.status_code == 409
    response = await schedule(panel, "nope", run_at.date().isoformat(), "09:00")
    assert response.status_code == 404
    assert await rows(panel) == []


async def test_pending_run_can_be_cancelled(panel: Panel) -> None:
    row = await scheduler_of(panel).create_one_time_run("plain", tomorrow_at(9, 0), {})
    response = await cancel(panel, "plain", row.id)
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/scripts/plain"
    [stored] = await rows(panel)
    assert stored.status is ScheduledRunStatus.CANCELLED
    assert scheduler_of(panel).next_run("plain") is None
    assert "No one-time runs are scheduled." in await detail(panel, "plain")
    again = await cancel(panel, "plain", row.id)
    assert again.status_code == 409
    assert "The one-time run was not cancelled" in again.text


async def test_started_or_foreign_run_cannot_be_cancelled(panel: Panel) -> None:
    started = await scheduler_of(panel).create_one_time_run("plain", tomorrow_at(9, 0), {})
    other = await scheduler_of(panel).create_one_time_run(
        "params", tomorrow_at(9, 0), {"links": "x"}
    )
    async with panel.app.state.db_sessionmaker() as session:
        await session.execute(
            update(ScheduledRun)
            .where(ScheduledRun.id == started.id)
            .values(status=ScheduledRunStatus.STARTED)
        )
        await session.commit()
    response = await cancel(panel, "plain", started.id)
    assert response.status_code == 409
    assert "it has already started" in response.text
    response = await cancel(panel, "plain", other.id)
    assert response.status_code == 409
    assert [row.status for row in await rows(panel)] == [
        ScheduledRunStatus.STARTED,
        ScheduledRunStatus.PENDING,
    ]
    assert (await cancel(panel, "nope", other.id)).status_code == 404


async def test_skipped_runs_are_listed_with_their_reasons(panel: Panel) -> None:
    day = datetime(2026, 1, 5, 9, 0, tzinfo=UTC)
    async with panel.app.state.db_sessionmaker() as session:
        for offset, reason in enumerate((MISSED_REASON, "secret TOKEN is missing")):
            session.add(
                ScheduledRun(
                    script_id="plain",
                    run_at=day + timedelta(hours=offset),
                    status=ScheduledRunStatus.SKIPPED,
                    reason=reason,
                )
            )
        await session.commit()
    html = await detail(panel, "plain")
    assert "Skipped one-time runs" in html
    assert "Marten was not running at the scheduled time." in html
    assert "The run could not be started: secret TOKEN is missing" in html
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = await detail(panel, "plain")
    assert "Pominięte jednorazowe uruchomienia" in html
    assert "Marten nie działał w zaplanowanym czasie." in html
    assert "secret TOKEN is missing" in html


async def test_form_and_errors_in_polish(panel: Panel) -> None:
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = await detail(panel, "plain")
    for text in ("Zaplanuj jednorazowe uruchomienie", "Data", "Godzina", "Zaplanuj uruchomienie"):
        assert text in html
    yesterday = (utcnow().astimezone(WARSAW) - timedelta(days=1)).date().isoformat()
    response = await schedule(panel, "plain", yesterday, "10:00")
    assert "Wybierz czas w przyszłości." in response.text
    assert "Uruchomienie nie zostało zaplanowane." in response.text


async def test_forms_require_the_csrf_token(panel: Panel) -> None:
    row = await scheduler_of(panel).create_one_time_run("plain", tomorrow_at(9, 0), {})
    data = {"csrf_token": "forged", "run_date": "2030-01-01", "run_time": "10:00"}
    response = await panel.client.post(f"{PREFIX}/scripts/plain/one-time-runs", data=data)
    assert response.status_code == 403
    url = f"{PREFIX}/scripts/plain/one-time-runs/{row.id}/cancel"
    assert (await panel.client.post(url, data={"csrf_token": "forged"})).status_code == 403
    assert [r.status for r in await rows(panel)] == [ScheduledRunStatus.PENDING]


async def test_forms_require_authentication(pages_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        create = await client.post(f"{PREFIX}/scripts/plain/one-time-runs", data={"x": "1"})
        cancelled = await client.post(
            f"{PREFIX}/scripts/plain/one-time-runs/1/cancel", data={"csrf_token": "x"}
        )
    assert create.status_code == 303
    assert create.headers["location"] == f"{PREFIX}/login"
    assert cancelled.status_code == 303
    assert cancelled.headers["location"] == f"{PREFIX}/login"


@pytest.mark.parametrize(
    "scheduled_run_id", ["abc", "0", "9223372036854775808", "99999999999999999999999"]
)
async def test_impossible_ids_cannot_be_cancelled(panel: Panel, scheduled_run_id: str) -> None:
    response = await cancel(panel, "plain", scheduled_run_id)
    assert response.status_code == 409
    assert response.headers["content-type"].startswith("text/html")
    assert "The one-time run was not cancelled" in response.text


async def test_date_out_of_range_is_explained(panel: Panel) -> None:
    response = await schedule(panel, "plain", "0001-01-01", "00:00")
    assert response.status_code == 422
    assert "Enter a date within the next 100 years." in response.text
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    response = await schedule(panel, "plain", "9999-12-31", "23:00")
    assert response.status_code == 422
    assert "Podaj datę nie późniejszą niż za 100 lat." in response.text
    assert await rows(panel) == []


async def test_pending_parameters_are_shown_as_scripts_get_them(panel: Panel) -> None:
    params = [{"name": "flag", "label": "Flag", "type": "checkbox"}]
    write_script(panel.app.state.settings.scripts_dir, "flagged", {"params": params})
    await panel.app.state.manifests.reload()
    await scheduler_of(panel).create_one_time_run("flagged", tomorrow_at(9, 0), {"flag": True})
    await scheduler_of(panel).create_one_time_run(
        "params", tomorrow_at(9, 0), {"links": "<b>bold</b>"}
    )
    assert "<code>flag=true</code>" in await detail(panel, "flagged")
    html = await detail(panel, "params")
    assert "<code>links=&lt;b&gt;bold&lt;/b&gt;</code>" in html
    assert "<b>bold</b>" not in html


async def test_skipped_run_without_a_reason_says_so(panel: Panel) -> None:
    async with panel.app.state.db_sessionmaker() as session:
        session.add(
            ScheduledRun(
                script_id="plain",
                run_at=datetime(2026, 1, 5, 9, 0, tzinfo=UTC),
                status=ScheduledRunStatus.SKIPPED,
            )
        )
        await session.commit()
    html = await detail(panel, "plain")
    assert "No reason was recorded." in html
    assert "The run could not be started: <" not in html


@pytest.mark.parametrize(
    ("kind", "status"),
    [(ScheduleErrorKind.UNKNOWN_SCRIPT, 404), (ScheduleErrorKind.INVALID_MANIFEST, 409)],
)
async def test_script_gone_or_broken_while_scheduling(
    panel: Panel, monkeypatch: pytest.MonkeyPatch, kind: ScheduleErrorKind, status: int
) -> None:
    async def refuse(script_id: str, run_at: datetime, params: object) -> None:
        raise ScheduleError(kind, script_id)

    monkeypatch.setattr(scheduler_of(panel), "create_one_time_run", refuse)
    response = await schedule(panel, "plain", tomorrow_at(9, 0).date().isoformat(), "09:00")
    assert response.status_code == status
    assert await rows(panel) == []
