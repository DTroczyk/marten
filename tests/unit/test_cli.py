"""Tests for the command line entry point."""

import asyncio
import io
import os
import subprocess
import sys
import urllib.error
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from argon2 import PasswordHasher
from fastapi import FastAPI

from marten import __main__ as cli
from marten.config import load_settings
from marten.main import begin_shutdown, create_app

needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any folder")


@pytest.fixture(autouse=True)
def data_dir(env: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A writable ``DATA_DIR``: ``serve`` checks it before it starts the server."""
    env.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture
def read_only_data_dir(env: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Path]:
    """A ``DATA_DIR`` the app user can read but not write to."""
    folder = tmp_path / "data"
    folder.mkdir(mode=0o500)
    env.setenv("DATA_DIR", str(folder))
    yield folder
    folder.chmod(0o700)


def test_invalid_configuration_exits_with_clear_message(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.delenv("APP_SECRET_KEY")
    assert cli.main(["serve"]) == cli.EXIT_CONFIGURATION_ERROR
    err = capsys.readouterr().err
    assert "marten: invalid configuration:" in err
    assert "APP_SECRET_KEY: required setting is missing" in err
    assert "Traceback" not in err


@needs_non_root
@pytest.mark.parametrize("reload", [False, True])
def test_serve_rejects_a_data_dir_it_cannot_write_to(
    env: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    read_only_data_dir: Path,
    reload: bool,
) -> None:
    servers = record_servers(env)
    env.setattr("uvicorn.run", lambda app, **kwargs: servers.append(app))
    args = ["serve", "--reload"] if reload else ["serve"]
    assert cli.main(args) == cli.EXIT_CONFIGURATION_ERROR
    assert servers == []
    err = capsys.readouterr().err
    assert f"DATA_DIR: {read_only_data_dir} is not writable" in err
    assert f"uid {os.geteuid()}" in err
    assert "Traceback" not in err


def record_servers(env: pytest.MonkeyPatch, *, started: bool = True) -> list[uvicorn.Server]:
    """Make the server's ``run`` record the server instead of serving."""
    servers: list[uvicorn.Server] = []

    def fake_run(self: uvicorn.Server, sockets: Any = None) -> None:
        servers.append(self)
        self.started = started

    env.setattr(cli._Server, "run", fake_run)
    return servers


def test_serve_runs_uvicorn_with_the_app(env: pytest.MonkeyPatch) -> None:
    servers = record_servers(env)
    assert cli.main(["serve", "--port", "9000"]) == 0
    [server] = servers
    config = server.config
    assert isinstance(config.app, FastAPI)
    assert config.app.state.settings.app_secret_key is not None
    assert config.host == "0.0.0.0"  # noqa: S104
    assert config.port == 9000
    assert config.log_config is None
    assert config.proxy_headers is False
    assert config.timeout_graceful_shutdown == cli.GRACEFUL_SHUTDOWN_TIMEOUT


def test_serve_reports_a_server_that_did_not_start(env: pytest.MonkeyPatch) -> None:
    record_servers(env, started=False)
    assert cli.main(["serve"]) == cli.EXIT_STARTUP_FAILURE


def test_serve_ends_quietly_on_ctrl_c(env: pytest.MonkeyPatch) -> None:
    def interrupted(self: uvicorn.Server, sockets: Any = None) -> None:
        self.started = True
        raise KeyboardInterrupt

    env.setattr(cli._Server, "run", interrupted)
    assert cli.main(["serve"]) == 0


async def test_server_shutdown_tells_the_app_first(env: pytest.MonkeyPatch) -> None:
    app = create_app(load_settings())
    app.state.shutting_down = asyncio.Event()
    seen: list[bool] = []

    async def uvicorn_shutdown(self: uvicorn.Server, sockets: Any = None) -> None:
        seen.append(app.state.shutting_down.is_set())

    env.setattr(uvicorn.Server, "shutdown", uvicorn_shutdown)
    await cli._Server(uvicorn.Config(app), app).shutdown()
    assert seen == [True]


def test_begin_shutdown_before_startup_does_nothing(env: pytest.MonkeyPatch) -> None:
    app = create_app(load_settings())
    begin_shutdown(app)
    assert not hasattr(app.state, "shutting_down")


def test_reload_uses_the_factory_import_string(env: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    env.setattr("uvicorn.run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert cli.main(["serve", "--reload"]) == 0
    [(app, kwargs)] = calls
    assert app == "marten.main:create_app"
    assert kwargs["factory"] is True
    assert kwargs["reload"] is True
    assert kwargs["timeout_graceful_shutdown"] == cli.GRACEFUL_SHUTDOWN_TIMEOUT
    # TRUSTED_PROXIES is applied by Marten; uvicorn must not rewrite the client first.
    assert kwargs["proxy_headers"] is False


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


def test_hash_password_prompts_twice_and_prints_only_the_hash(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in ("APP_SECRET_KEY", "APP_PASSWORD_HASH"):
        monkeypatch.delenv(name, raising=False)
    prompts: list[str] = []

    def fake_getpass(prompt: str) -> str:
        prompts.append(prompt)
        return "s3cret"

    monkeypatch.setattr("getpass.getpass", fake_getpass)
    assert cli.main(["hash-password"]) == 0
    output = capsys.readouterr()
    password_hash = output.out.strip()
    assert len(prompts) == 2
    assert password_hash.startswith("$argon2id$")
    assert "\n" not in password_hash
    assert PasswordHasher().verify(password_hash, "s3cret")
    assert "s3cret" not in output.out + output.err


def test_hash_password_rejects_mismatched_prompts(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answers = iter(["first", "second"])
    monkeypatch.setattr("getpass.getpass", lambda prompt: next(answers))
    assert cli.main(["hash-password"]) == cli.EXIT_INVALID_INPUT
    output = capsys.readouterr()
    assert output.out == ""
    assert "do not match" in output.err


def test_hash_password_reads_one_line_from_stdin(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("pass word\r\nignored\n"))
    assert cli.main(["hash-password", "--stdin"]) == 0
    assert PasswordHasher().verify(capsys.readouterr().out.strip(), "pass word")


def test_hash_password_rejects_empty_password(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert cli.main(["hash-password", "--stdin"]) == cli.EXIT_INVALID_INPUT
    assert "must not be empty" in capsys.readouterr().err


def test_command_line_prints_no_dsa_deprecation_warning() -> None:
    """asyncssh's DSA warning is filtered outside pytest too, and nothing else (issue #115)."""
    result = subprocess.run(
        [sys.executable, "-W", "error", "-m", "marten", "hash-password", "--stdin"],
        input="secret\n",
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert result.stderr == ""
    assert result.returncode == 0
    assert result.stdout.startswith("$argon2")


def test_serve_reports_unsupported_auth_mode(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("AUTH_MODE", "proxy")
    env.setenv("TRUSTED_PROXIES", "10.0.0.1")
    env.setattr("uvicorn.run", lambda app, **kwargs: None)
    assert cli.main(["serve"]) == cli.EXIT_CONFIGURATION_ERROR
    assert "AUTH_MODE: proxy is not implemented yet" in capsys.readouterr().err
