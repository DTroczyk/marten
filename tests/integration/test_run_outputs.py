"""Tests for output files on the run page, their preview and their download."""

import asyncio
import html
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest
import yaml
from fastapi import FastAPI

from marten.db.models import Run, RunStatus, RunTrigger
from marten.logs.outputs import output_folder
from marten.main import create_app
from marten.runner.service import RunService
from marten.web.i18n import LANGUAGE_COOKIE
from tests.integration.test_auth import PASSWORD_HASH, running, sign_in

PREFIX = "/marten"
SAMPLE = "hunter2-sample-value"
"""A value listed as a script secret in ``secrets.env``."""

WRITER = """\
printf '# Recipe\\n\\nUse <b>%s</b> & salt.\\n' "$TOKEN" > "$RUN_OUTPUT_DIR/recipe.md"
mkdir "$RUN_OUTPUT_DIR/data"
printf 'a,b\\n' > "$RUN_OUTPUT_DIR/data/rows.csv"
printf '\\000\\001' > "$RUN_OUTPUT_DIR/image.png"
printf 'zażółć' > "$RUN_OUTPUT_DIR/notatka ąę.txt"
"""


def add_script(scripts: Path, script_id: str, body: str, secrets: list[str] | None = None) -> None:
    folder = scripts / script_id
    folder.mkdir()
    (folder / "run.sh").write_text(body)
    manifest: dict[str, object] = {
        "name": script_id.title(),
        "run": {"target": "local", "command": "run.sh"},
    }
    if secrets:
        manifest["secrets"] = secrets
    (folder / "script.yaml").write_text(yaml.safe_dump(manifest))


class Panel:
    def __init__(self, app: FastAPI, client: httpx.AsyncClient, root: Path) -> None:
        self.app = app
        self.client = client
        self.root = root

    async def run(self, script_id: str) -> int:
        runs: RunService = self.app.state.runs
        run_id = await runs.start_run(script_id, RunTrigger.MANUAL, {})
        await asyncio.wait_for(runs.wait(run_id), 30)
        return run_id

    async def get(self, path: str) -> httpx.Response:
        return await self.client.get(f"{PREFIX}{path}")

    async def preview(self, run_id: int, path: str) -> httpx.Response:
        return await self.get(f"/runs/{run_id}/output/preview?path={quote(path)}")

    async def download(self, run_id: int, path: str) -> httpx.Response:
        return await self.get(f"/runs/{run_id}/output?path={quote(path)}")


@pytest.fixture
def outputs_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
        env.setenv(f"{name.upper()}_DIR", str(tmp_path / name))
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("BASE_PATH", PREFIX)
    (tmp_path / "config" / "secrets.env").write_text(f"TOKEN={SAMPLE}\n")
    add_script(tmp_path / "scripts", "writer", WRITER, secrets=["TOKEN"])
    add_script(tmp_path / "scripts", "quiet", "true\n")
    return env


@pytest.fixture
async def panel(outputs_env: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[Panel]:
    app = create_app()
    async with running(app) as client:
        await sign_in(client, prefix=PREFIX)
        yield Panel(app, client, tmp_path)
        await app.state.runs.aclose()


async def test_output_routes_require_authentication(outputs_env: pytest.MonkeyPatch) -> None:
    async with running(create_app()) as client:
        preview = await client.get(f"{PREFIX}/runs/1/output/preview?path=a.txt")
        download = await client.get(f"{PREFIX}/runs/1/output?path=a.txt")
    assert preview.status_code == 303
    assert download.status_code == 303


async def test_run_page_lists_the_output_files(panel: Panel) -> None:
    run_id = await panel.run("writer")
    page = (await panel.get(f"/runs/{run_id}")).text
    assert "<h2>Output files</h2>" in page
    names = re.findall(r"<td><code>(.*?)</code></td>", page)
    assert names == ["data/rows.csv", "image.png", "notatka ąę.txt", "recipe.md"]
    base = f"{PREFIX}/runs/{run_id}/output"
    assert f'href="{base}/preview?path=recipe.md"' in page
    assert f'href="{base}/preview?path=data%2Frows.csv"' in page
    assert f'href="{base}/preview?path=image.png"' not in page
    assert f'href="{base}?path=image.png" download' in page
    assert "4 byte" in page  # data/rows.csv


async def test_run_without_output_files_says_so(panel: Panel) -> None:
    run_id = await panel.run("quiet")
    page = (await panel.get(f"/runs/{run_id}")).text
    assert "<h2>Output files</h2>" in page
    assert "This run wrote no output files." in page


async def test_host_and_skipped_runs_have_no_output_section(panel: Panel) -> None:
    sessionmaker = panel.app.state.db_sessionmaker
    async with sessionmaker() as session:
        host = Run(
            script_id="writer", trigger=RunTrigger.MANUAL, target="host", status=RunStatus.SUCCEEDED
        )
        skipped = Run(
            script_id="writer", trigger=RunTrigger.CRON, target="local", status=RunStatus.SKIPPED
        )
        session.add_all([host, skipped])
        await session.commit()
    folder = output_folder(panel.root / "data", "writer", host.id)
    folder.mkdir(parents=True)
    (folder / "a.txt").write_text("x")
    for run_id in (host.id, skipped.id):
        page = (await panel.get(f"/runs/{run_id}")).text
        assert "Output files" not in page
    assert (await panel.download(host.id, "a.txt")).status_code == 404
    assert (await panel.preview(host.id, "a.txt")).status_code == 404


async def test_preview_masks_secrets_and_escapes_html(panel: Panel) -> None:
    run_id = await panel.run("writer")
    response = await panel.preview(run_id, "recipe.md")
    assert response.status_code == 200
    page = response.text
    assert SAMPLE not in page
    assert "<title>recipe.md · Run #" in page
    text = re.search(r'<pre class="output-preview" id="output-text"[^>]*>(.*?)</pre>', page, re.S)
    assert text is not None
    assert html.unescape(text.group(1)) == "# Recipe\n\nUse <b>***</b> & salt.\n"
    assert "&lt;b&gt;" in text.group(1)
    assert 'data-copy-target="output-text" hidden' in page
    assert "js/copy.js" in page
    assert f'href="{PREFIX}/runs/{run_id}/output?path=recipe.md" download' in page


async def test_preview_is_hidden_when_secrets_cannot_be_read(panel: Panel) -> None:
    run_id = await panel.run("writer")
    (panel.root / "config" / "secrets.env").write_bytes(b"TOKEN=\xff\n")
    page = (await panel.preview(run_id, "recipe.md")).text
    assert "The content is hidden because the script's secrets cannot be read" in page
    assert "output-text" not in page
    assert "js/copy.js" not in page
    download = await panel.download(run_id, "recipe.md")
    assert download.status_code == 200


async def test_files_without_a_preview_explain_why(panel: Panel) -> None:
    run_id = await panel.run("writer")
    page = (await panel.preview(run_id, "image.png")).text
    assert "This file cannot be previewed as text. Download it to see it." in page
    assert "output-text" not in page


async def test_download_sends_the_raw_file(panel: Panel) -> None:
    run_id = await panel.run("writer")
    response = await panel.download(run_id, "recipe.md")
    assert response.status_code == 200
    assert response.content == f"# Recipe\n\nUse <b>{SAMPLE}</b> & salt.\n".encode()
    assert response.headers["content-type"] == "application/octet-stream"
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"recipe.md\"; filename*=UTF-8''recipe.md"
    )
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"
    binary = await panel.download(run_id, "image.png")
    assert binary.content == b"\x00\x01"


async def test_download_names_non_ascii_files(panel: Panel) -> None:
    run_id = await panel.run("writer")
    response = await panel.download(run_id, "notatka ąę.txt")
    assert response.content == "zażółć".encode()
    assert response.headers["content-disposition"] == (
        "attachment; filename=\"notatka __.txt\"; filename*=UTF-8''notatka%20%C4%85%C4%99.txt"
    )


@pytest.mark.parametrize("path", ["../log.txt", "/etc/passwd", "missing.txt", "data", ""])
async def test_paths_outside_the_output_folder_are_not_found(panel: Panel, path: str) -> None:
    run_id = await panel.run("writer")
    assert (await panel.download(run_id, path)).status_code == 404
    assert (await panel.preview(run_id, path)).status_code == 404


async def test_symlinked_files_are_not_served(panel: Panel) -> None:
    run_id = await panel.run("writer")
    folder = output_folder(panel.root / "data", "writer", run_id)
    (folder / "secrets.txt").symlink_to(panel.root / "config" / "secrets.env")
    page = (await panel.get(f"/runs/{run_id}")).text
    assert "secrets.txt" not in page
    assert (await panel.download(run_id, "secrets.txt")).status_code == 404
    assert (await panel.preview(run_id, "secrets.txt")).status_code == 404


async def test_unknown_runs_are_not_found(panel: Panel) -> None:
    assert (await panel.download(999, "a.txt")).status_code == 404
    assert (await panel.preview(999, "a.txt")).status_code == 404
    assert (await panel.get("/runs/abc/output?path=a.txt")).status_code == 404


async def test_output_pages_in_polish(panel: Panel) -> None:
    run_id = await panel.run("writer")
    panel.client.cookies.set(LANGUAGE_COOKIE, "pl")
    page = (await panel.get(f"/runs/{run_id}")).text
    assert "Pliki wynikowe" in page
    assert "Output files" not in page
    preview = (await panel.preview(run_id, "recipe.md")).text
    assert "Kopiuj" in preview
    assert "Pobierz" in preview
