"""Tests for the run form on the script detail page under ``BASE_PATH``."""

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import func, select

from marten.db.models import Run, RunStatus, RunTrigger
from marten.main import create_app
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, csrf_token_in, running, sign_in
from tests.integration.test_run_pages import PREFIX, Panel

PARAMS: list[dict[str, Any]] = [
    {"name": "title", "label": "Title <i>", "type": "text", "default": "untitled"},
    {
        "name": "links",
        "label": "Links (one per line)",
        "type": "textarea",
        "required": True,
        "help": "Full URLs & nothing else",
    },
    {"name": "count", "label": "Count", "type": "number", "default": 3},
    {"name": "dry_run", "label": "Dry run", "type": "checkbox", "default": True},
    {"name": "mode", "label": "Mode", "type": "select", "options": ["fast", "slow"]},
    {"name": "csrf_token", "label": "Token", "type": "text"},
]

ECHO_PARAMS = (
    'printf "%s|%s|%s|%s|%s|%s\\n" "$PARAM_TITLE" "$PARAM_LINKS" "$PARAM_COUNT" '
    '"$PARAM_DRY_RUN" "$PARAM_MODE" "$PARAM_CSRF_TOKEN"\n'
)


def write_script(
    scripts_dir: Path, script_id: str, extra_fields: dict[str, Any], body: str
) -> None:
    folder = scripts_dir / script_id
    folder.mkdir()
    (folder / "run.sh").write_text(body)
    manifest = {"name": script_id.title(), "run": {"target": "local", "command": "run.sh"}}
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest | extra_fields))


@pytest.fixture
def form_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    scripts = tmp_path / "scripts"
    write_script(scripts, "params", {"params": PARAMS}, ECHO_PARAMS)
    write_script(scripts, "plain", {}, "echo plain\n")
    write_script(scripts, "secret", {"secrets": ["API_TOKEN"]}, "echo never\n")
    (scripts / "broken").mkdir()
    (scripts / "broken" / "script.yaml").write_text("name: Broken\n")
    return env


@pytest.fixture
async def panel(form_env: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client)
        await app.state.runs.aclose()


async def detail(panel: Panel, script_id: str) -> str:
    response = await panel.client.get(f"{PREFIX}/scripts/{script_id}")
    assert response.status_code == 200
    return response.text


async def submit(panel: Panel, script_id: str, **fields: str) -> Any:
    token = csrf_token_in(await detail(panel, script_id))
    data = {"csrf_token": token} | {f"param.{name}": value for name, value in fields.items()}
    return await panel.client.post(f"{PREFIX}/scripts/{script_id}/run", data=data)


async def run_count(panel: Panel) -> int:
    async with panel.app.state.db_sessionmaker() as session:
        return int((await session.execute(select(func.count()).select_from(Run))).scalar_one())


async def load_run(panel: Panel, run_id: int) -> Run:
    async with panel.app.state.db_sessionmaker() as session:
        run: Run | None = await session.get(Run, run_id)
    assert run is not None
    return run


def run_id_from(location: str) -> int:
    match = re.fullmatch(rf"{PREFIX}/runs/(\d+)", location)
    assert match is not None, location
    return int(match.group(1))


async def test_form_shows_a_field_per_parameter(panel: Panel) -> None:
    html = await detail(panel, "params")
    assert f'<form method="post" action="{PREFIX}/scripts/params/run" class="run-form">' in html
    assert '<label for="param-title">Title &lt;i&gt;</label>' in html
    assert (
        '<input type="text" id="param-title" name="param.title" maxlength="32768" value="untitled">'
        in html
    )
    assert (
        '<textarea id="param-links" name="param.links" required aria-describedby='
        '"param-links-help" maxlength="32768" rows="4">\n</textarea>' in html
    )
    assert '<small id="param-links-help" class="help">Full URLs &amp; nothing else</small>' in html
    assert (
        '<input type="number" step="any" inputmode="decimal" id="param-count" '
        'name="param.count" value="3">' in html
    )
    assert (
        '<input type="checkbox" id="param-dry_run" name="param.dry_run" value="true" checked>'
        in html
    )
    assert '<option value="" selected>(none)</option>' in html
    assert '<option value="fast">fast</option>' in html
    assert 'name="param.csrf_token"' in html
    assert ">Run now</button>" in html


async def test_form_chrome_is_translated_but_manifest_text_is_not(panel: Panel) -> None:
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    html = await detail(panel, "params")
    assert ">Uruchom teraz</button>" in html
    assert "Title &lt;i&gt;" in html
    assert "Full URLs &amp; nothing else" in html


async def test_script_without_params_has_only_the_button(panel: Panel) -> None:
    html = await detail(panel, "plain")
    form = html[html.index('<form method="post" action="/marten/scripts/plain/run"') :]
    form = form[: form.index("</form>")]
    assert 'name="param.' not in form
    assert ">Run now</button>" in form


async def test_invalid_script_has_no_form(panel: Panel) -> None:
    html = await detail(panel, "broken")
    assert '/scripts/broken/run"' not in html
    response = await submit(panel, "broken")
    assert response.status_code == 409
    assert "Invalid manifest" in response.text
    assert await run_count(panel) == 0


async def test_unknown_script_is_a_404(panel: Panel) -> None:
    token = csrf_token_in(await detail(panel, "plain"))
    response = await panel.client.post(f"{PREFIX}/scripts/nope/run", data={"csrf_token": token})
    assert response.status_code == 404


async def test_submitting_starts_a_manual_run(panel: Panel) -> None:
    response = await submit(
        panel,
        "params",
        title="Hello",
        links="a\r\nb",
        count="2.5",
        mode="slow",
        csrf_token="not the token",  # noqa: S106  # a parameter value, not a secret
    )
    assert response.status_code == 303
    run_id = run_id_from(response.headers["location"])
    await asyncio.wait_for(panel.runs.wait(run_id), 30)
    run = await load_run(panel, run_id)
    assert run.trigger is RunTrigger.MANUAL
    assert run.status is RunStatus.SUCCEEDED
    assert run.params == {
        "title": "Hello",
        "links": "a\nb",
        "count": 2.5,
        "dry_run": False,
        "mode": "slow",
        "csrf_token": "not the token",
    }
    page = await panel.client.get(response.headers["location"])
    assert '<span class="log-text">Hello|a</span>' in page.text
    assert '<span class="log-text">b|2.5|false|slow|not the token</span>' in page.text


async def test_script_without_params_runs(panel: Panel) -> None:
    response = await submit(panel, "plain")
    assert response.status_code == 303
    run_id = run_id_from(response.headers["location"])
    await asyncio.wait_for(panel.runs.wait(run_id), 30)
    assert (await load_run(panel, run_id)).status is RunStatus.SUCCEEDED


async def test_invalid_values_show_errors_next_to_fields(panel: Panel) -> None:
    response = await submit(
        panel, "params", title="<kept>", links="  ", count="1e999", dry_run="true", mode="medium"
    )
    assert response.status_code == 422
    html = response.text
    assert "The run was not started. Check the fields below." in html
    assert (
        '<textarea id="param-links" name="param.links" required aria-invalid="true" '
        'aria-describedby="param-links-error param-links-help" maxlength="32768" rows="4">\n  '
        "</textarea>" in html
    )
    assert '<small id="param-links-error" class="error">This field is required.</small>' in html
    assert 'aria-describedby="param-count-error" value="1e999">' in html
    assert "This number is too large." in html
    assert '<small id="param-mode-error" class="error">Choose one of the options.</small>' in html
    assert 'name="param.title" maxlength="32768" value="&lt;kept&gt;">' in html
    assert 'name="param.dry_run" value="true" checked>' in html
    assert 'id="param-title-error"' not in html
    assert await run_count(panel) == 0


async def test_unchecked_box_is_kept_unchecked(panel: Panel) -> None:
    response = await submit(panel, "params", links="", count="x")
    assert response.status_code == 422
    assert 'name="param.dry_run" value="true">' in response.text
    assert "Enter a number, for example 3 or 2.5." in response.text


async def test_errors_are_translated(panel: Panel) -> None:
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    response = await submit(panel, "params", links="", count="x", dry_run="maybe", title="a\0b")
    assert response.status_code == 422
    html = response.text
    assert "To pole jest wymagane." in html
    assert "Wpisz liczbę, na przykład 3 lub 2.5." in html
    assert "Zaznacz pole albo zostaw je puste." in html
    assert "Usuń znaki NUL." in html
    assert "This field is required." not in html


async def test_start_error_is_shown_on_the_form(panel: Panel) -> None:
    response = await submit(panel, "secret")
    assert response.status_code == 409
    assert "These secrets are missing from secrets.env: API_TOKEN." in response.text
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    polish = await submit(panel, "secret")
    assert "Brakuje tych sekretów w pliku secrets.env: API_TOKEN." in polish.text
    assert await run_count(panel) == 0


async def test_unmaskable_secret_is_explained_with_plural_forms(panel: Panel) -> None:
    config_dir = panel.app.state.settings.config_dir
    (config_dir / "secrets.env").write_text("API_TOKEN=abc\n")
    response = await submit(panel, "secret")
    assert response.status_code == 409
    assert "shorter than 4 characters, so they cannot be masked in the log: API_TOKEN." in (
        response.text
    )
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    polish = await submit(panel, "secret")
    assert "krótsze niż 4 znaki, więc nie można ich ukryć w logu: API_TOKEN." in polish.text


async def test_shutdown_refusal_is_explained(panel: Panel) -> None:
    await panel.runs.aclose()
    response = await submit(panel, "plain")
    assert response.status_code == 409
    assert "Marten is shutting down. Try again in a moment." in response.text


async def test_too_long_values_are_rejected(panel: Panel) -> None:
    response = await submit(panel, "params", links="a", title="x" * (32 * 1024 + 1))
    assert response.status_code == 422
    assert "This value is too long: at most 32 KiB." in response.text
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    polish = await submit(panel, "params", links="a", title="ż" * (16 * 1024 + 1))
    assert polish.status_code == 422
    assert "Ta wartość jest za długa: najwyżej 32 KiB." in polish.text


async def test_values_too_long_together_are_rejected(panel: Panel) -> None:
    text = "x" * 32 * 1024
    response = await submit(panel, "params", links=text, title=text, csrf_token="x")  # noqa: S106
    assert response.status_code == 422
    assert "The values are too long together: at most 64 KiB." in response.text
    assert await run_count(panel) == 0


async def test_unknown_field_is_explained(panel: Panel) -> None:
    response = await submit(panel, "params", links="a", ghost="boo")
    assert response.status_code == 422
    assert (
        "The script has no parameters named ghost any more. Reload the page and try again."
        in response.text
    )
    assert "The run was not started. Check the fields below." not in response.text
    assert await run_count(panel) == 0


async def test_skipped_run_redirects_to_its_page(panel: Panel) -> None:
    gated = panel.use_gated_executor()
    first = await panel.runs.start_run("plain", RunTrigger.MANUAL, {})
    await gated.wait_started(first)
    response = await submit(panel, "plain")
    assert response.status_code == 303
    skipped = run_id_from(response.headers["location"])
    assert (await load_run(panel, skipped)).status is RunStatus.SKIPPED
    page = await panel.client.get(response.headers["location"])
    assert "This run was skipped because the script was already running." in page.text
    gated.release[first].set()
    await panel.runs.wait(first)


async def test_form_requires_the_csrf_token(panel: Panel) -> None:
    response = await panel.client.post(f"{PREFIX}/scripts/plain/run", data={"csrf_token": "forged"})
    assert response.status_code == 403
    response = await panel.client.post(f"{PREFIX}/scripts/plain/run")
    assert response.status_code == 403
    assert await run_count(panel) == 0


async def test_form_requires_authentication(form_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        response = await client.post(f"{PREFIX}/scripts/plain/run", data={"csrf_token": "x"})
    assert response.status_code == 303
    assert response.headers["location"] == f"{PREFIX}/login"
