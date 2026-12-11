"""Tests for the environment of local scripts and choosing their interpreter."""

from pathlib import Path

import pytest

from marten.config import inherited_script_environment
from marten.runner.environment import RunContext, build_environment, check_secret_names
from marten.runner.errors import RunStartError
from marten.runner.interpreters import interpreter_argv

SENTINEL = "sentinel-app-secret-value"


def context(output_dir: Path | None = Path("/data/runs/demo/7/output")) -> RunContext:
    return RunContext(
        run_id=7,
        trigger="manual",
        params={"count": 3, "dry_run": True, "links": "a\nb"},
        output_dir=output_dir,
    )


def test_environment_contains_allowlist_run_values_params_and_secrets() -> None:
    inherited = {
        "PATH": "/usr/bin",
        "HOME": "/home/marten",
        "LANG": "C.UTF-8",
        "APP_SECRET_KEY": SENTINEL,
        "UV_PROJECT_ENVIRONMENT": "/app/.venv",
        "TZ": "Asia/Tokyo",
    }
    environment = build_environment(
        context(),
        inherited=inherited,
        timezone="Europe/Warsaw",
        data_dir=Path("/data"),
        secrets={"OLLAMA_URL": "http://ollama:11434"},
    )
    assert environment == {
        "PATH": "/usr/bin",
        "HOME": "/home/marten",
        "LANG": "C.UTF-8",
        "TZ": "Europe/Warsaw",
        "UV_CACHE_DIR": "/data/uv-cache",
        "RUN_ID": "7",
        "RUN_TRIGGER": "manual",
        "RUN_OUTPUT_DIR": "/data/runs/demo/7/output",
        "PARAM_COUNT": "3",
        "PARAM_DRY_RUN": "true",
        "PARAM_LINKS": "a\nb",
        "OLLAMA_URL": "http://ollama:11434",
    }


def test_runs_without_output_folder_get_no_output_variable() -> None:
    environment = build_environment(
        context(output_dir=None), inherited={}, timezone="UTC", data_dir=Path("/d"), secrets={}
    )
    assert "RUN_OUTPUT_DIR" not in environment


def test_secrets_may_replace_inherited_values() -> None:
    environment = build_environment(
        context(), inherited={"PATH": "/bin"}, timezone="UTC", data_dir=Path("/d"),
        secrets={"PATH": "/opt/bin"},
    )  # fmt: skip
    assert environment["PATH"] == "/opt/bin"


@pytest.mark.parametrize("name", ["TZ", "UV_CACHE_DIR", "RUN_ID", "RUN_EXTRA", "PARAM_COUNT"])
def test_secret_names_must_not_clash_with_marten_variables(name: str) -> None:
    with pytest.raises(RunStartError, match=name):
        check_secret_names(["OK_NAME", name])


def test_other_secret_names_are_fine() -> None:
    check_secret_names(["OLLAMA_URL", "RUNNER", "PATH"])


def test_only_allowlisted_variables_are_inherited(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv("LANG", "C.UTF-8")
    monkeypatch.delenv("LC_ALL", raising=False)
    monkeypatch.setenv("APP_SECRET_KEY", SENTINEL)
    monkeypatch.setenv("SEQ_API_KEY", SENTINEL)
    inherited = inherited_script_environment()
    assert inherited["PATH"] == "/usr/bin"
    assert inherited["LANG"] == "C.UTF-8"
    assert set(inherited) <= {"PATH", "HOME", "LANG"}
    assert SENTINEL not in inherited.values()


def test_python_scripts_run_with_uv_and_shell_scripts_with_bash() -> None:
    assert interpreter_argv(Path("/s/demo/main.py")) == ["uv", "run", "/s/demo/main.py"]
    assert interpreter_argv(Path("/s/demo/run.sh")) == ["bash", "/s/demo/run.sh"]


@pytest.mark.parametrize(("path", "fragment"), [("/s/a.rb", ".rb"), ("/s/a", "without")])
def test_other_files_have_no_interpreter(path: str, fragment: str) -> None:
    with pytest.raises(RunStartError, match=fragment):
        interpreter_argv(Path(path))
