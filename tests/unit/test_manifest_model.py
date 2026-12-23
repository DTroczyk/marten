"""Tests for the script.yaml model and its validation rules."""

import re
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

from marten.manifest.model import (
    MAX_REPORTED_ERRORS,
    InvalidManifestError,
    ManifestError,
    ScriptManifest,
    SelectParam,
    load_manifest,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
HOSTS = frozenset({"host"})


@pytest.fixture
def script_dir(tmp_path: Path) -> Path:
    """A script folder containing ``main.py`` and ``run.sh``."""
    folder = tmp_path / "scripts" / "demo"
    folder.mkdir(parents=True)
    (folder / "main.py").write_text("print('hi')\n")
    (folder / "run.sh").write_text("echo hi\n")
    return folder


def minimal(**overrides: Any) -> dict[str, Any]:
    """A minimal valid local manifest with ``overrides`` applied."""
    data: dict[str, Any] = {"name": "Demo", "run": {"target": "local", "command": "main.py"}}
    data.update(overrides)
    return data


def load(data: object, script_dir: Path, hosts: frozenset[str] = HOSTS) -> ScriptManifest:
    return load_manifest(data, script_dir=script_dir, host_names=hosts)


def errors_of(data: object, script_dir: Path, hosts: frozenset[str] = HOSTS) -> list[ManifestError]:
    with pytest.raises(InvalidManifestError) as info:
        load(data, script_dir, hosts)
    return list(info.value.errors)


def assert_error(errors: list[ManifestError], location: str, fragment: str) -> None:
    assert any(e.location == location and fragment in e.message for e in errors), errors


def spec_examples() -> list[dict[str, Any]]:
    """The YAML examples in spec §4."""
    spec = (REPO_ROOT / "docs" / "spec.md").read_text(encoding="utf-8")
    section = spec.split("## 4. Script manifest", 1)[1].split("\n## 5.", 1)[0]
    blocks = re.findall(r"```yaml\n(.*?)```", section, flags=re.DOTALL)
    return [yaml.safe_load(block) for block in blocks]


def test_spec_has_examples() -> None:
    assert len(spec_examples()) >= 2


@pytest.mark.parametrize("data", spec_examples(), ids=lambda d: str(d["name"]))
def test_spec_examples_are_valid(data: dict[str, Any], script_dir: Path) -> None:
    manifest = load(data, script_dir)
    assert manifest.name == data["name"]


@pytest.mark.parametrize("example", ["recipes", "backup"])
def test_repository_examples_are_valid(example: str) -> None:
    folder = REPO_ROOT / "examples" / "scripts" / example
    data = yaml.safe_load((folder / "script.yaml").read_text(encoding="utf-8"))
    assert load(data, folder).name


def test_defaults(script_dir: Path) -> None:
    manifest = load(minimal(), script_dir)
    assert manifest.description is None
    assert manifest.params == []
    assert manifest.schedule.cron is None
    assert manifest.timeout == timedelta(hours=1)
    assert manifest.keep_runs is None
    assert manifest.concurrency == "skip"
    assert manifest.secrets == []
    assert manifest.notify is True


def test_full_manifest(script_dir: Path) -> None:
    manifest = load(
        minimal(
            description="Everything set",
            params=[
                {"name": "title", "label": "Title", "type": "text", "default": "x", "help": "?"},
                {"name": "notes", "label": "Notes", "type": "textarea"},
                {"name": "count", "label": "Count", "type": "number", "default": 2.5},
                {"name": "force", "label": "Force", "type": "checkbox", "default": False},
                {
                    "name": "mode",
                    "label": "Mode",
                    "type": "select",
                    "options": ["a", "b"],
                    "default": "b",
                },
            ],
            schedule={"cron": "30 2 * * 1-5"},
            timeout="15m",
            keep_runs=10,
            concurrency="queue",
            secrets=["OLLAMA_URL", "_TOKEN"],
            notify=False,
        ),
        script_dir,
    )
    assert [p.type for p in manifest.params] == ["text", "textarea", "number", "checkbox", "select"]
    assert isinstance(manifest.params[4], SelectParam)
    assert manifest.timeout == timedelta(minutes=15)
    assert manifest.concurrency == "queue"


def test_effective_keep_runs(script_dir: Path) -> None:
    assert load(minimal(), script_dir).effective_keep_runs(3) == 3
    assert load(minimal(keep_runs=7), script_dir).effective_keep_runs(3) == 7


def test_shell_script_is_a_valid_local_command(script_dir: Path) -> None:
    assert load(minimal(run={"target": "local", "command": "run.sh"}), script_dir)


def test_local_command_in_subfolder(script_dir: Path) -> None:
    (script_dir / "bin").mkdir()
    (script_dir / "bin" / "task.py").write_text("")
    assert load(minimal(run={"target": "local", "command": "bin/task.py"}), script_dir)


@pytest.mark.parametrize(
    ("data", "location", "fragment"),
    [
        (minimal(colour="red"), "colour", "unknown field"),
        (minimal(run={"target": "local", "command": "main.py", "x": 1}), "run.x", "unknown field"),
        ({"run": {"target": "local", "command": "main.py"}}, "name", "required field is missing"),
        ({"name": "Demo"}, "run", "required field is missing"),
        (minimal(run={"target": "local"}), "run.command", "required field is missing"),
        (minimal(name=123), "name", "valid string"),
        (minimal(name=""), "name", "at least 1"),
        (minimal(schedule={"cron": "* * * *"}), "schedule.cron", "exactly 5 fields"),
        (minimal(schedule={"cron": "0 * * * * *"}), "schedule.cron", "got 6"),
        (minimal(schedule={"cron": "61 * * * *"}), "schedule.cron", "invalid cron"),
        (minimal(schedule={"cron": "0 0 31 2 *"}), "schedule.cron", "never matches"),
        (minimal(schedule={"cron": "0 0 30 2 *"}), "schedule.cron", "never matches"),
        (minimal(schedule={"cron": "0 2 * * *", "tz": "UTC"}), "schedule.tz", "unknown field"),
        (minimal(timeout="1.5h"), "timeout", "invalid duration"),
        (minimal(timeout="0s"), "timeout", "invalid duration"),
        (minimal(timeout="1h30m"), "timeout", "invalid duration"),
        (minimal(timeout="99999999999999d"), "timeout", "duration is too long"),
        (minimal(timeout=3600), "timeout", "must be a duration"),
        (minimal(keep_runs=0), "keep_runs", "greater than or equal to 1"),
        (minimal(keep_runs=101), "keep_runs", "less than or equal to 100"),
        (minimal(keep_runs="3"), "keep_runs", "valid integer"),
        (minimal(concurrency="parallel"), "concurrency", "'skip' or 'queue'"),
        (minimal(secrets=["ollama_url"]), "secrets.0", "should match pattern"),
        (minimal(secrets=["1KEY"]), "secrets.0", "should match pattern"),
        (minimal(notify="yes"), "notify", "valid boolean"),
    ],
)
def test_manifest_field_rules(
    data: dict[str, Any], location: str, fragment: str, script_dir: Path
) -> None:
    assert_error(errors_of(data, script_dir), location, fragment)


def text_param(**overrides: Any) -> dict[str, Any]:
    param: dict[str, Any] = {"name": "value", "label": "Value", "type": "text"}
    param.update(overrides)
    return param


@pytest.mark.parametrize(
    ("params", "location", "fragment"),
    [
        ([text_param(), text_param()], "params", "duplicate parameter name(s): value"),
        ([text_param(name="Value")], "params.0.name", "should match pattern"),
        ([text_param(name="1st")], "params.0.name", "should match pattern"),
        ([text_param(name="with-dash")], "params.0.name", "should match pattern"),
        ([text_param(label="")], "params.0.label", "at least 1"),
        ([{"name": "value", "label": "Value"}], "params.0", "parameter needs a type"),
        ([text_param(type="date")], "params.0", "does not match any of the expected tags"),
        ([text_param(colour="red")], "params.0.colour", "unknown field"),
        ([text_param(type="select")], "params.0.options", "required field is missing"),
        ([text_param(type="select", options=[])], "params.0.options", "at least 1"),
        ([text_param(type="select", options=["a", "a"])], "params.0.options", "unique"),
        (
            [text_param(type="select", options=["a", "b"], default="c")],
            "params.0.default",
            "not one of the options",
        ),
        ([text_param(type="select", options=[1, 2])], "params.0.options.0", "valid string"),
        ([text_param(default=5)], "params.0.default", "valid string"),
        ([text_param(type="textarea", default=False)], "params.0.default", "valid string"),
        ([text_param(type="number", default="5")], "params.0.default", "must be a number"),
        ([text_param(type="number", default=True)], "params.0.default", "must be a number"),
        ([text_param(type="checkbox", default="true")], "params.0.default", "valid boolean"),
        ([text_param(type="text", options=["a"])], "params.0.options", "unknown field"),
        ([text_param(required="yes")], "params.0.required", "valid boolean"),
        ([text_param(default="a\0b")], "params.0.default", "NUL"),
        ([text_param(type="textarea", default="\0")], "params.0.default", "NUL"),
        ([text_param(type="select", options=["a", "b\0"])], "params.0.options.1", "NUL"),
        ([text_param(default="a\ud800")], "params.0.default", "lone surrogates"),
        ([text_param(type="select", options=["\udfff"])], "params.0.options.0", "lone surrogates"),
        ([text_param(type="number", default=float("nan"))], "params.0.default", "finite"),
        ([text_param(type="number", default=float("-inf"))], "params.0.default", "finite"),
    ],
)
def test_param_rules(
    params: list[dict[str, Any]], location: str, fragment: str, script_dir: Path
) -> None:
    assert_error(errors_of(minimal(params=params), script_dir), location, fragment)


@pytest.mark.parametrize("default", [None, False])
def test_scheduled_script_cannot_require_an_unchecked_checkbox(
    default: bool | None, script_dir: Path
) -> None:
    box = text_param(type="checkbox", required=True, default=default)
    data = minimal(params=[box], schedule={"cron": "0 3 * * *"})
    assert_error(errors_of(data, script_dir), "", "must have default: true when schedule.cron")


def test_required_checkbox_is_fine_when_checked_or_unscheduled(script_dir: Path) -> None:
    box = text_param(type="checkbox", required=True)
    load(minimal(params=[box]), script_dir)
    checked = text_param(type="checkbox", required=True, default=True)
    load(minimal(params=[checked], schedule={"cron": "0 3 * * *"}), script_dir)


def test_unknown_target_lists_configured_hosts(script_dir: Path) -> None:
    errors = errors_of(minimal(run={"target": "nas", "command": "backup"}), script_dir)
    assert_error(errors, "run.target", "host 'nas' is not configured; use 'local' or one of: host")


def test_host_target_without_configured_hosts_hints_at_ssh(script_dir: Path) -> None:
    data = minimal(run={"target": "host", "command": "backup"})
    errors = errors_of(data, script_dir, hosts=frozenset())
    assert_error(errors, "run.target", "SSH_HOST defines the host named 'host'")
    assert not any(e.location == "run.command" for e in errors)


@pytest.mark.parametrize("target", ["Host", "1host", "my host", ""])
def test_target_must_look_like_a_host_name(target: str, script_dir: Path) -> None:
    errors = errors_of(minimal(run={"target": target, "command": "x"}), script_dir)
    assert_error(errors, "run.target", "should match pattern")


def test_host_script_with_secrets_is_rejected(script_dir: Path) -> None:
    data = minimal(run={"target": "host", "command": "backup"}, secrets=["NAS_TOKEN"])
    errors = errors_of(data, script_dir)
    assert errors == [
        ManifestError(
            "secrets",
            "host scripts cannot use secrets: they are not sent to host 'host' in this version"
            " (only parameters, RUN_ID and RUN_TRIGGER are); remove secrets or use"
            " run.target 'local'",
        )
    ]


@pytest.mark.parametrize("secrets", [None, []], ids=["omitted", "empty"])
def test_host_script_without_secrets_is_valid(secrets: list[str] | None, script_dir: Path) -> None:
    data = minimal(run={"target": "host", "command": "backup"})
    if secrets is not None:
        data["secrets"] = secrets
    assert load(data, script_dir).secrets == []


def test_local_script_with_secrets_is_valid(script_dir: Path) -> None:
    assert load(minimal(secrets=["OLLAMA_URL"]), script_dir).secrets == ["OLLAMA_URL"]


def test_host_secrets_rule_waits_for_a_valid_target(script_dir: Path) -> None:
    data = minimal(run={"target": "nas", "command": "backup"}, secrets=["NAS_TOKEN"])
    errors = errors_of(data, script_dir)
    assert {e.location for e in errors} == {"run.target"}


def test_host_command_is_not_checked_on_disk(script_dir: Path) -> None:
    data = minimal(run={"target": "host", "command": "/opt/scripts/backup.sh --offsite"})
    assert load(data, script_dir).run.command == "/opt/scripts/backup.sh --offsite"


@pytest.mark.parametrize("command", ["", "   "])
def test_host_command_must_not_be_blank(command: str, script_dir: Path) -> None:
    errors = errors_of(minimal(run={"target": "host", "command": command}), script_dir)
    assert any(e.location == "run.command" for e in errors), errors


@pytest.mark.parametrize(
    ("command", "fragment"),
    [
        ("missing.py", "file 'missing.py' not found"),
        ("../other/main.py", "must not contain '..'"),
        ("sub/../main.py", "must not contain '..'"),
        ("/etc/passwd.sh", "not an absolute path"),
        ("main.rb", "must be .py or .sh files"),
        ("main", "must be .py or .sh files"),
        ("main.py --verbose", "must be .py or .sh files"),
    ],
)
def test_local_command_rules(command: str, fragment: str, script_dir: Path) -> None:
    errors = errors_of(minimal(run={"target": "local", "command": command}), script_dir)
    assert_error(errors, "run.command", fragment)


def test_local_command_must_be_a_file(script_dir: Path) -> None:
    (script_dir / "folder.py").mkdir()
    errors = errors_of(minimal(run={"target": "local", "command": "folder.py"}), script_dir)
    assert_error(errors, "run.command", "not found")


def test_local_command_symlink_escape_is_rejected(script_dir: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.py"
    outside.write_text("")
    (script_dir / "link.py").symlink_to(outside)
    errors = errors_of(minimal(run={"target": "local", "command": "link.py"}), script_dir)
    assert_error(errors, "run.command", "resolves outside the script folder")


def test_local_command_symlink_inside_folder_is_allowed(script_dir: Path) -> None:
    (script_dir / "alias.py").symlink_to(script_dir / "main.py")
    assert load(minimal(run={"target": "local", "command": "alias.py"}), script_dir)


def test_all_errors_are_reported_at_once(script_dir: Path) -> None:
    errors = errors_of(minimal(timeout="soon", keep_runs=0, extra=True), script_dir)
    assert {e.location for e in errors} == {"timeout", "keep_runs", "extra"}


def test_error_messages_do_not_include_values(script_dir: Path) -> None:
    errors = errors_of(minimal(secrets=["not-a-secret-name-but-a-value"]), script_dir)
    assert all("not-a-secret-name-but-a-value" not in e.message for e in errors)


def test_error_text() -> None:
    error = InvalidManifestError([ManifestError("name", "required"), ManifestError("", "bad")])
    assert str(error) == "name: required; bad"


def test_model_requires_validation_context() -> None:
    with pytest.raises(TypeError, match="load_manifest"):
        ScriptManifest.model_validate(minimal())


def test_leap_day_cron_is_valid(script_dir: Path) -> None:
    assert load(minimal(schedule={"cron": "0 0 29 2 *"}), script_dir).schedule.cron


def test_reported_errors_are_capped(script_dir: Path) -> None:
    errors = errors_of(
        minimal(**{f"field{i}": 1 for i in range(MAX_REPORTED_ERRORS + 7)}), script_dir
    )
    assert len(errors) == MAX_REPORTED_ERRORS + 1
    assert errors[-1] == ManifestError("", "... and 7 more")
