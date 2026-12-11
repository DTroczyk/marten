"""Tests for the app factory and the health endpoint."""

from pathlib import Path

import httpx
import pytest

from marten import __version__
from marten.config import load_settings
from marten.main import create_app, manifest_registry


def client_for(env: pytest.MonkeyPatch) -> httpx.AsyncClient:
    app = create_app(load_settings())
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_health_reports_status_and_version(env: pytest.MonkeyPatch) -> None:
    async with client_for(env) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok", "version": __version__}


async def test_routes_are_served_under_base_path(env: pytest.MonkeyPatch) -> None:
    env.setenv("BASE_PATH", "/marten/")
    async with client_for(env) as client:
        assert (await client.get("/marten/health")).status_code == 200
        assert (await client.get("/health")).status_code == 404


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json"])
async def test_api_docs_are_disabled(env: pytest.MonkeyPatch, path: str) -> None:
    async with client_for(env) as client:
        assert (await client.get(path)).status_code == 404


def test_factory_loads_settings_from_environment(env: pytest.MonkeyPatch) -> None:
    env.setenv("TZ", "Europe/Warsaw")
    assert create_app().state.settings.tz == "Europe/Warsaw"


async def test_lifespan_loads_scripts(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    folder = scripts / "demo"
    folder.mkdir(parents=True)
    (folder / "script.yaml").write_text("name: Demo\nrun:\n  target: host\n  command: x\n")
    env.setenv("SCRIPTS_DIR", str(scripts))
    env.setenv("DATA_DIR", str(tmp_path / "data"))
    env.setenv("SSH_HOST", "nas.internal")
    app = create_app()
    async with app.router.lifespan_context(app):
        [entry] = manifest_registry(app).entries
        assert entry.id == "demo"
        assert entry.valid
