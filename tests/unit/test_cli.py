"""Tests for the command line entry point."""

import urllib.error
from typing import Any

import pytest

from marten import __main__ as cli


def test_invalid_configuration_exits_with_clear_message(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.delenv("APP_SECRET_KEY")
    assert cli.main(["serve"]) == cli.EXIT_CONFIGURATION_ERROR
    err = capsys.readouterr().err
    assert "marten: invalid configuration:" in err
    assert "APP_SECRET_KEY: required setting is missing" in err
    assert "Traceback" not in err


def test_serve_runs_uvicorn_with_the_app(env: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    env.setattr("uvicorn.run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert cli.main(["serve", "--port", "9000"]) == 0
    [(app, kwargs)] = calls
    assert app.state.settings.app_secret_key is not None
    assert kwargs == {"host": "0.0.0.0", "port": 9000, "log_config": None}  # noqa: S104


def test_reload_uses_the_factory_import_string(env: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    env.setattr("uvicorn.run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert cli.main(["serve", "--reload"]) == 0
    [(app, kwargs)] = calls
    assert app == "marten.main:create_app"
    assert kwargs["factory"] is True
    assert kwargs["reload"] is True


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None


def test_healthcheck_calls_health_under_base_path(env: pytest.MonkeyPatch) -> None:
    env.setenv("BASE_PATH", "/marten")
    urls: list[str] = []

    def fake_urlopen(url: str, timeout: float) -> _FakeResponse:
        urls.append(url)
        return _FakeResponse(200)

    env.setattr("urllib.request.urlopen", fake_urlopen)
    assert cli.main(["healthcheck"]) == 0
    assert urls == ["http://127.0.0.1:8000/marten/health"]


def test_healthcheck_fails_when_server_is_down(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(url: str, timeout: float) -> _FakeResponse:
        raise urllib.error.URLError("connection refused")

    env.setattr("urllib.request.urlopen", refuse)
    assert cli.main(["healthcheck", "--port", "9"]) == cli.EXIT_UNHEALTHY
    assert "unhealthy" in capsys.readouterr().err
