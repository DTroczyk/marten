"""Tests for the command line entry point."""

import io
import urllib.error
from typing import Any

import pytest
from argon2 import PasswordHasher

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
    assert kwargs == {
        "host": "0.0.0.0",  # noqa: S104
        "port": 9000,
        "log_config": None,
        "proxy_headers": False,
    }


def test_reload_uses_the_factory_import_string(env: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, dict[str, Any]]] = []
    env.setattr("uvicorn.run", lambda app, **kwargs: calls.append((app, kwargs)))
    assert cli.main(["serve", "--reload"]) == 0
    [(app, kwargs)] = calls
    assert app == "marten.main:create_app"
    assert kwargs["factory"] is True
    assert kwargs["reload"] is True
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


def test_serve_reports_unsupported_auth_mode(
    env: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    env.setenv("AUTH_MODE", "proxy")
    env.setenv("TRUSTED_PROXIES", "10.0.0.1")
    env.setattr("uvicorn.run", lambda app, **kwargs: None)
    assert cli.main(["serve"]) == cli.EXIT_CONFIGURATION_ERROR
    assert "AUTH_MODE: proxy is not implemented yet" in capsys.readouterr().err
