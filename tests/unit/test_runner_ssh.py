"""Tests for the SSH executor that need no SSH server: the remote command and start errors.

The remote command is run here with a local ``sh -c``, which is what the remote user's
login shell does with it, to prove the values arrive unchanged.
"""

import asyncio
import os
import socket
from pathlib import Path

import asyncssh
import pytest

from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest
from marten.runner.hosts import HostConfig
from marten.runner.output import Stream
from marten.runner.ssh import (
    GROUP_MARKER,
    SshExecutor,
    _GroupMarker,
    build_remote_command,
    recorded_exit_code,
    remote_environment,
)
from tests.processes import wait_until_dead

MARKER = f"{GROUP_MARKER}test"

TRICKY_VALUES = {
    "PARAM_SPACES": "two  words ",
    "PARAM_SINGLE": "it's",
    "PARAM_DOUBLE": 'say "hi"',
    "PARAM_SUBSTITUTION": "$(touch pwned) ${HOME} $HOME",
    "PARAM_BACKTICKS": "`touch pwned`",
    "PARAM_NEWLINES": "line 1\nline 2\n",
    "PARAM_UNICODE": "zażółć gęślą jaźń 😀",
    "PARAM_EMPTY": "",
    "PARAM_SHELL": "a;b|c&d>e<f *?[x] \\ -n ~",
    "RUN_ID": "42",
    "RUN_TRIGGER": "manual",
}


async def run_locally(
    remote_command: str, cwd: Path, shell: str = "/bin/sh"
) -> tuple[int, list[str]]:
    """Run the command as a login shell would; return the exit code and stdout lines."""
    process = await asyncio.create_subprocess_exec(
        shell,
        "-c",
        remote_command,
        cwd=cwd,
        env={"PATH": os.environ["PATH"], "SHELL": shell},
        stdout=asyncio.subprocess.PIPE,
    )
    stdout, _ = await process.communicate()
    assert process.returncode is not None
    return process.returncode, stdout.decode().splitlines()


def print_hex(names: list[str]) -> str:
    """A command printing the bytes of each variable as hex, one line per variable."""
    return "; ".join(f'printf "%s" "${name}" | od -An -tx1 | tr -d " \\n"; echo' for name in names)


def without_marker(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.startswith(MARKER)]


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
async def test_values_reach_the_command_unchanged(tmp_path: Path, shell: str) -> None:
    names = list(TRICKY_VALUES)
    command = build_remote_command(print_hex(names), TRICKY_VALUES, MARKER)
    exit_code, lines = await run_locally(command, tmp_path, shell)
    assert exit_code == 0
    assert without_marker(lines) == [TRICKY_VALUES[name].encode().hex() for name in names]
    assert not (tmp_path / "pwned").exists()


async def test_the_command_is_interpreted_once_by_the_login_shell(tmp_path: Path) -> None:
    command = build_remote_command('cd / && echo "in $(pwd)" | tr a-z A-Z', {}, MARKER)
    _, lines = await run_locally(command, tmp_path)
    assert without_marker(lines) == ["IN /"]


async def test_the_marker_reports_the_process_group_of_the_command(tmp_path: Path) -> None:
    command = build_remote_command("cut -d ' ' -f 5 /proc/$$/stat", {}, MARKER)
    _, lines = await run_locally(command, tmp_path)
    markers = [line for line in lines if line.startswith(MARKER)]
    assert len(markers) == 1
    assert lines[0] == markers[0]
    pgid = markers[0].removeprefix(f"{MARKER} ")
    assert without_marker(lines) == [pgid]


async def test_exit_status_is_passed_on(tmp_path: Path) -> None:
    exit_code, lines = await run_locally(
        build_remote_command("echo done; exit 7", {}, MARKER), tmp_path
    )
    assert exit_code == 7
    assert without_marker(lines) == ["done"]


async def test_background_processes_end_with_the_command(tmp_path: Path) -> None:
    command = build_remote_command("sleep 300 & echo $!", {}, MARKER)
    exit_code, lines = await run_locally(command, tmp_path)
    assert exit_code == 0
    assert await wait_until_dead(int(without_marker(lines)[0]))


def test_only_run_and_param_variables_are_sent() -> None:
    environment = {
        "RUN_ID": "1",
        "RUN_TRIGGER": "cron",
        "RUN_OUTPUT_DIR": "/data/runs/x/1/output",
        "PARAM_NAME": "value",
        "PATH": "/usr/bin",
        "TZ": "UTC",
        "UV_CACHE_DIR": "/data/uv-cache",
        "API_TOKEN": "secret-value",
    }
    assert remote_environment(environment) == {
        "RUN_ID": "1",
        "RUN_TRIGGER": "cron",
        "PARAM_NAME": "value",
    }


@pytest.mark.parametrize("name", ["PARAM_A B", "PARAM_$(x)", "1ABC", "", "PARAM_a"])
def test_invalid_variable_names_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a valid variable name"):
        build_remote_command("true", {name: "x"}, MARKER)


def test_marker_must_be_a_plain_word() -> None:
    with pytest.raises(ValueError, match="marker"):
        build_remote_command("true", {}, "$(reboot)")


async def test_group_marker_is_taken_out_once() -> None:
    lines: list[tuple[Stream, str]] = []

    async def collect(stream: Stream, text: str) -> None:
        lines.append((stream, text))

    group = _GroupMarker(MARKER, collect)
    for text in ["before", f"{MARKER} 1", f"{MARKER} x1", f"{MARKER} 123", f"{MARKER} 456"]:
        await group("stdout", text)
    assert group.pgid == 123
    assert lines == [
        ("stdout", "before"),
        ("stdout", f"{MARKER} 1"),
        ("stdout", f"{MARKER} x1"),
        ("stdout", f"{MARKER} 456"),
    ]


@pytest.fixture(autouse=True)
def local_user_name(monkeypatch: pytest.MonkeyPatch) -> None:
    """asyncssh needs the app's user name; the test container may have no passwd entry."""
    monkeypatch.setenv("USER", "marten-tests")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


def make_host(tmp_path: Path, *, port: int = 22) -> HostConfig:
    key = asyncssh.generate_private_key("ssh-ed25519")
    key_path = tmp_path / "id_ed25519"
    key_path.write_bytes(key.export_private_key())
    known_hosts_path = tmp_path / "known_hosts"
    known_hosts_path.write_text("")
    return HostConfig("host", "127.0.0.1", port, "runner", key_path, known_hosts_path)


async def start_error(host: HostConfig, environment: dict[str, str] | None = None) -> str:
    request = ExecutionRequest(Path("/"), "true", environment or {}, timeout=10)

    async def ignore(stream: Stream, text: str) -> None:
        raise AssertionError(text)

    with pytest.raises(RunStartError) as error:
        await SshExecutor(host, connect_timeout=5).run(request, ignore)
    return str(error.value)


async def test_missing_client_key(tmp_path: Path) -> None:
    host = make_host(tmp_path)
    host.key_path.unlink()
    message = await start_error(host)
    assert message.startswith("cannot read the SSH client key of host 'host'")


async def test_client_key_that_is_not_a_private_key(tmp_path: Path) -> None:
    host = make_host(tmp_path)
    host.key_path.write_text("not-a-key sentinel-key-material\n")
    message = await start_error(host)
    assert "is not an unencrypted private key" in message
    assert "sentinel" not in message


async def test_encrypted_client_key_is_refused(tmp_path: Path) -> None:
    host = make_host(tmp_path)
    key = asyncssh.generate_private_key("ssh-ed25519")
    unlock_words = f"sentinel-{os.getpid()}"
    host.key_path.write_bytes(key.export_private_key("pkcs8-pem", passphrase=unlock_words))
    message = await start_error(host)
    assert "is not an unencrypted private key" in message
    assert "sentinel" not in message


async def test_missing_known_hosts(tmp_path: Path) -> None:
    host = make_host(tmp_path)
    host.known_hosts_path.unlink()
    message = await start_error(host)
    assert message.startswith("cannot read the known_hosts file of host 'host'")


async def test_connection_refused(tmp_path: Path) -> None:
    port = free_port()
    message = await start_error(make_host(tmp_path, port=port))
    assert message.startswith(f"cannot connect to host 'host' (127.0.0.1:{port})")


async def test_too_long_command_is_refused_before_connecting(tmp_path: Path) -> None:
    # Every quote becomes five characters in the remote command: 30 KiB grow to 150 KiB.
    host = make_host(tmp_path, port=free_port())
    message = await start_error(host, {"PARAM_TEXT": "'" * 30 * 1024})
    assert message.startswith("parameters too long for a remote run")


@pytest.mark.parametrize("error", [KeyError, OSError])
async def test_unknown_local_user_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: type[Exception]
) -> None:
    def no_user() -> str:
        raise error

    monkeypatch.setattr("getpass.getuser", no_user)
    message = await start_error(make_host(tmp_path, port=free_port()))
    assert message.endswith("the app's user name is unknown (set USER)")


async def test_other_invalid_settings_get_a_generic_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def invalid(*args: object, **kwargs: object) -> None:
        msg = "sentinel detail /config/ssh/id_ed25519"
        raise ValueError(msg)

    monkeypatch.setattr(asyncssh, "connect", invalid)
    message = await start_error(make_host(tmp_path))
    assert message == "invalid SSH settings for host 'host' (127.0.0.1:22)"


@pytest.mark.parametrize(
    ("status", "recorded"),
    [(0, 0), (1, 1), (128, 128), (130, -2), (143, -15), (137, -9), (255, 255)],
)
def test_signal_statuses_are_recorded_as_negative_signal_numbers(
    status: int, recorded: int
) -> None:
    assert recorded_exit_code(status) == recorded


def job_control_shell(tmp_path: Path) -> str:
    """A login shell that enables job control, as ``set -m`` in a startup file would."""
    shell = tmp_path / "job-control-shell"
    shell.write_text('#!/bin/bash\nexec /bin/bash -m "$@"\n')
    shell.chmod(0o755)
    return str(shell)


async def test_job_control_in_the_login_shell_keeps_status_and_group(tmp_path: Path) -> None:
    shell = job_control_shell(tmp_path)
    command = build_remote_command("cut -d ' ' -f 5 /proc/$$/stat; exit 3", {}, MARKER)
    exit_code, lines = await run_locally(command, tmp_path, shell)
    assert exit_code == 3
    assert lines[0].startswith(MARKER)
    assert without_marker(lines) == [lines[0].removeprefix(f"{MARKER} ")]
