"""Tests for the SSH executor that need no SSH server: the remote command and start errors.

The remote command is run here with a local ``sh -c``, which is what the remote user's
login shell does with it, to prove the values arrive unchanged.
"""

import asyncio
import logging
import os
import shlex
import signal
import socket
from pathlib import Path
from types import SimpleNamespace
from typing import cast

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
    build_group_check,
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


async def ended_group() -> int:
    """The id of a process group that existed and has ended."""
    process = await asyncio.create_subprocess_exec("true", start_new_session=True)
    await process.wait()
    return process.pid


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
async def test_group_check_passes_once_the_group_has_ended(tmp_path: Path, shell: str) -> None:
    exit_code, lines = await run_locally(build_group_check(await ended_group()), tmp_path, shell)
    assert (exit_code, lines) == (0, [])


@pytest.mark.parametrize("shell", ["/bin/sh", "/bin/bash"])
async def test_group_check_reports_processes_that_stay(tmp_path: Path, shell: str) -> None:
    process = await asyncio.create_subprocess_exec("sleep", "30", start_new_session=True)
    try:
        check = build_group_check(process.pid, attempts=2, interval=0.05)
        exit_code, lines = await run_locally(check, tmp_path, shell)
    finally:
        process.kill()
        await process.wait()
    assert (exit_code, lines) == (1, ["processes are still running after SIGKILL"])


ZSH_KILL = 'kill() { echo "zsh:kill:1: kill $4 failed: $MESSAGE" >&2; return 1; }; '
"""A bash function failing like zsh's ``kill`` builtin, which writes errno text in lower case."""


@pytest.mark.parametrize(
    ("message", "exit_code"), [("no such process", 0), ("operation not permitted", 1)]
)
async def test_group_check_understands_zsh_messages(
    tmp_path: Path, message: str, exit_code: int
) -> None:
    check = f"MESSAGE={shlex.quote(message)}; {ZSH_KILL}{build_group_check(123)}"
    result, lines = await run_locally(check, tmp_path, "/bin/bash")
    expected = [] if exit_code == 0 else [f"zsh:kill:1: kill -123 failed: {message}"]
    assert (result, lines) == (exit_code, expected)


@pytest.mark.parametrize("pgid", [-5, 0, 1])
def test_group_check_refuses_groups_that_mean_more_than_one_run(pgid: int) -> None:
    with pytest.raises(ValueError, match="process group"):
        build_group_check(pgid)


class FakeConnection:
    """Answers every remote command with ``result``, or raises ``error``."""

    def __init__(
        self, *, exit_status: int = 0, stdout: str = "", stderr: str = "", error: bool = False
    ) -> None:
        self.result = SimpleNamespace(exit_status=exit_status, stdout=stdout, stderr=stderr)
        self.error = error
        self.commands: list[str] = []

    async def run(self, command: str, **_: object) -> SimpleNamespace:
        self.commands.append(command)
        if self.error:
            raise asyncssh.ChannelOpenError(asyncssh.OPEN_CONNECT_FAILED, "closed")
        return self.result

    def connection(self) -> asyncssh.SSHClientConnection:
        return cast(asyncssh.SSHClientConnection, self)


async def check_group(
    tmp_path: Path, connection: FakeConnection, failure: str | None
) -> list[tuple[Stream, str]]:
    lines: list[tuple[Stream, str]] = []

    async def collect(stream: Stream, text: str) -> None:
        lines.append((stream, text))

    executor = SshExecutor(make_host(tmp_path))
    await executor._check_group(connection.connection(), 123, failure, collect)
    return lines


async def test_group_that_has_ended_is_not_reported(tmp_path: Path) -> None:
    connection = FakeConnection(exit_status=0)
    assert await check_group(tmp_path, connection, "Operation not permitted") == []
    [command] = connection.commands
    assert "kill -s 0 -- -123" in command


async def test_group_still_running_is_reported(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    connection = FakeConnection(exit_status=1, stdout="sh: 1: kill: Operation not permitted\n")
    with caplog.at_level(logging.WARNING, logger="marten.runner.ssh"):
        lines = await check_group(tmp_path, connection, None)
    assert lines == [
        (
            "stderr",
            "marten: the command may still be running on host 'host' (127.0.0.1:22): could "
            "not stop process group 123 (sh: 1: kill: Operation not permitted)",
        )
    ]
    assert "may still be running" in caplog.text


async def test_failed_kill_is_reported_when_the_check_cannot_run(tmp_path: Path) -> None:
    connection = FakeConnection(error=True)
    [(stream, text)] = await check_group(tmp_path, connection, "Operation not permitted")
    assert stream == "stderr"
    assert text.endswith("could not stop process group 123 (Operation not permitted)")
    assert await check_group(tmp_path, connection, None) == []


@pytest.mark.parametrize(
    ("connection", "reached", "failure"),
    [
        (FakeConnection(exit_status=0), True, None),
        (
            FakeConnection(exit_status=1, stderr="bash: kill: (-123) - No such process"),
            False,
            None,
        ),
        (
            FakeConnection(exit_status=1, stderr="zsh:kill:1: kill -123 failed: no such process"),
            False,
            None,
        ),
        (
            FakeConnection(exit_status=1, stderr="sh: 1: kill: Operation not permitted\n"),
            True,
            "sh: 1: kill: Operation not permitted",
        ),
        (FakeConnection(exit_status=2), True, "kill exited with status 2"),
        (FakeConnection(error=True), True, None),
    ],
)
async def test_signal_reports_why_kill_failed(
    tmp_path: Path, connection: FakeConnection, reached: bool, failure: str | None
) -> None:
    executor = SshExecutor(make_host(tmp_path))
    result = await executor._signal(connection.connection(), 123, signal.SIGTERM)
    assert result == (reached, failure)
