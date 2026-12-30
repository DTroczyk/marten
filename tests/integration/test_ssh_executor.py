"""Tests for the SSH executor against a disposable SSH server container (make test-ssh).

The server (tests/integration/sshd) generates its host key and a client key at start and
shares them through a volume; nothing is committed. Skipped unless
``MARTEN_TEST_SSH_HOST`` names the server.
"""

import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import replace
from pathlib import Path

import asyncssh
import pytest

from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest, ExecutionResult
from marten.runner.hosts import HostConfig
from marten.runner.output import Stream
from marten.runner.ssh import SshExecutor

SSH_HOST = os.environ.get("MARTEN_TEST_SSH_HOST")
SHARED = Path(os.environ.get("MARTEN_TEST_SSH_SHARED", "/shared"))

pytestmark = [
    pytest.mark.ssh,
    pytest.mark.skipif(SSH_HOST is None, reason="needs the SSH test server: make test-ssh"),
]

POLL_INTERVAL = 0.1


class Collector:
    def __init__(self) -> None:
        self.lines: list[tuple[Stream, str]] = []
        self.first_line = asyncio.Event()

    async def __call__(self, stream: Stream, text: str) -> None:
        self.lines.append((stream, text))
        self.first_line.set()

    def texts(self, stream: Stream = "stdout") -> list[str]:
        return [text for line_stream, text in self.lines if line_stream == stream]


def marten_lines(output: Collector) -> list[str]:
    """The lines Marten itself added to the run's stderr."""
    return [text for text in output.texts("stderr") if text.startswith("marten: ")]


def known_hosts_for(public_key_file: Path) -> str:
    """A known_hosts line pinning the key in ``public_key_file`` for the test server."""
    algorithm, key, *_ = public_key_file.read_text().split()
    return f"{SSH_HOST} {algorithm} {key}\n"


def host_config(tmp_path: Path, user: str, *, known_hosts: str, port: int = 22) -> HostConfig:
    assert SSH_HOST is not None
    known_hosts_path = tmp_path / "known_hosts"
    known_hosts_path.write_text(known_hosts)
    return HostConfig(
        name="host",
        address=SSH_HOST,
        port=port,
        user=user,
        key_path=SHARED / "client_key",
        known_hosts_path=known_hosts_path,
    )


@pytest.fixture(params=["runner", "posix"])
def host(request: pytest.FixtureRequest, tmp_path: Path) -> HostConfig:
    """The test server, once with a bash and once with a dash login shell."""
    user: str = request.param
    return host_config(tmp_path, user, known_hosts=known_hosts_for(SHARED / "host_key.pub"))


def fast(host: HostConfig, *, kill_grace: float = 1.0) -> SshExecutor:
    return SshExecutor(host, kill_grace=kill_grace, cancel_grace=1.0, drain_timeout=2.0)


async def run(
    host: HostConfig,
    command: str,
    *,
    environment: Mapping[str, str] | None = None,
    seconds: float = 20.0,
    executor: SshExecutor | None = None,
) -> tuple[ExecutionResult, Collector]:
    request = ExecutionRequest(Path("/scripts/x"), command, environment or {}, timeout=seconds)
    collector = Collector()
    result = await (executor or fast(host)).run(request, collector)
    return result, collector


async def remote_pid_is_gone(host: HostConfig, pid: str, seconds: float = 5.0) -> bool:
    """Poll the server until process ``pid`` no longer exists."""
    check = f"kill -0 {int(pid)} 2>/dev/null && echo alive || echo gone"
    for _ in range(int(seconds / POLL_INTERVAL)):
        _, output = await run(host, check)
        if output.texts() == ["gone"]:
            return True
        await asyncio.sleep(POLL_INTERVAL)
    return False


async def test_output_and_quoted_values_arrive_unchanged(host: HostConfig) -> None:
    tricky = 'it\'s "quoted" $(touch ~/pwned) `id` ${HOME}\nline 2 zażółć 😀'
    environment = {
        "RUN_ID": "17",
        "RUN_TRIGGER": "manual",
        "PARAM_TEXT": tricky,
        "PARAM_EMPTY": "",
        "RUN_OUTPUT_DIR": "/data/runs/x/17/output",
        "API_TOKEN": "sentinel-secret-value",
        "PATH": "/sentinel/path",
    }
    command = (
        'printf "%s" "$PARAM_TEXT" | od -An -tx1 | tr -d " \\n"; echo; '
        'echo "[$PARAM_EMPTY] $RUN_ID $RUN_TRIGGER"; '
        'echo "${RUN_OUTPUT_DIR-unset} ${API_TOKEN-unset}"; echo "$PATH"; '
        "test -e ~/pwned && echo pwned || echo safe"
    )
    result, output = await run(host, command, environment=environment)
    assert result == ExecutionResult(exit_code=0)
    lines = output.texts()
    assert lines[:3] == [tricky.encode().hex(), "[] 17 manual", "unset unset"]
    assert "/sentinel/path" not in lines[3]
    assert lines[4] == "safe"
    assert output.texts("stderr") == []


async def test_non_zero_exit_code_and_stderr(host: HostConfig) -> None:
    result, output = await run(host, "echo out; echo err >&2; exit 3")
    assert result == ExecutionResult(exit_code=3)
    assert output.lines.count(("stdout", "out")) == 1
    assert output.texts("stderr") == ["err"]


async def test_compound_commands_run_in_the_login_shell(host: HostConfig) -> None:
    result, output = await run(
        host, 'cd /etc && echo "$(pwd) $PARAM_X"', environment={"PARAM_X": "x"}
    )
    assert result.exit_code == 0
    assert output.texts() == ["/etc x"]


async def test_invalid_utf8_and_long_lines(host: HostConfig) -> None:
    executor = SshExecutor(host, max_line_bytes=1000)
    command = "printf '\\377ok\\n'; head -c 2500 /dev/zero | tr '\\0' a; echo"
    _, output = await run(host, command, executor=executor)
    assert output.texts() == ["�ok", "a" * 1000, "a" * 1000, "a" * 500]


async def test_timeout_terminates_the_remote_process_group(host: HostConfig) -> None:
    result, output = await run(host, "sleep 300 & echo $!; sleep 300", seconds=1.0)
    assert result == ExecutionResult(exit_code=-15, timed_out=True)
    [grandchild] = output.texts()
    assert not marten_lines(output)
    assert await remote_pid_is_gone(host, grandchild)


async def test_processes_ignoring_sigterm_are_killed_after_the_grace_period(
    host: HostConfig,
) -> None:
    command = "trap '' TERM; sleep 300 & echo $!; sleep 300"
    loop = asyncio.get_running_loop()
    started = loop.time()
    result, output = await run(host, command, seconds=1.0, executor=fast(host, kill_grace=0.5))
    assert result == ExecutionResult(exit_code=-9, timed_out=True)
    assert loop.time() - started < 10
    [grandchild] = output.texts()
    assert not marten_lines(output)
    assert await remote_pid_is_gone(host, grandchild)


async def test_background_processes_end_with_the_run(host: HostConfig) -> None:
    result, output = await run(host, "sleep 300 & echo $!; echo done")
    assert result == ExecutionResult(exit_code=0)
    grandchild, done = output.texts()
    assert done == "done"
    assert await remote_pid_is_gone(host, grandchild)


async def test_cancelling_terminates_the_remote_command(host: HostConfig) -> None:
    request = ExecutionRequest(Path("/scripts/x"), "echo $$; sleep 300", {}, timeout=60)
    collector = Collector()
    task = asyncio.create_task(fast(host).run(request, collector))
    await asyncio.wait_for(collector.first_line.wait(), 20)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not marten_lines(collector)
    [pid] = collector.texts()
    assert await remote_pid_is_gone(host, pid)


async def start_error(host: HostConfig) -> str:
    with pytest.raises(RunStartError) as error:
        await run(host, "echo should not run")
    return str(error.value)


async def test_unknown_host_key_is_rejected(tmp_path: Path) -> None:
    host = host_config(tmp_path, "runner", known_hosts="")
    message = await start_error(host)
    assert "not in its known_hosts file or has changed" in message


async def test_changed_host_key_is_rejected(tmp_path: Path) -> None:
    known_hosts = known_hosts_for(SHARED / "other_host_key.pub")
    host = host_config(tmp_path, "runner", known_hosts=known_hosts)
    message = await start_error(host)
    assert "not in its known_hosts file or has changed" in message
    assert known_hosts.split()[2] not in message


async def test_unauthorized_client_key_is_rejected(tmp_path: Path) -> None:
    host = host_config(tmp_path, "runner", known_hosts=known_hosts_for(SHARED / "host_key.pub"))
    key_path = tmp_path / "other_key"
    key_path.write_bytes(asyncssh.generate_private_key("ssh-ed25519").export_private_key())
    host = replace(host, key_path=key_path)
    message = await start_error(host)
    assert message == f"host 'host' ({SSH_HOST}:22) did not accept Marten's SSH key"


async def test_connection_refused(tmp_path: Path) -> None:
    host = host_config(tmp_path, "runner", known_hosts="", port=2)
    message = await start_error(host)
    assert message.startswith(f"cannot connect to host 'host' ({SSH_HOST}:2)")


async def test_script_handling_sigterm_records_its_own_exit_status(host: HostConfig) -> None:
    command = "trap 'echo stopping; exit 0' TERM; echo ready; sleep 300 & wait"
    result, output = await run(host, command, seconds=1.0)
    assert result == ExecutionResult(exit_code=0, timed_out=True)
    assert output.texts() == ["ready", "stopping"]


async def test_lost_connection_ends_the_run_with_255(host: HostConfig) -> None:
    # The command's parent is the wrapper; the wrapper's parent is the sshd session process.
    command = "echo started; kill -s KILL $(cut -d ' ' -f 4 /proc/$PPID/stat); sleep 5"
    result, output = await run(host, command)
    assert result == ExecutionResult(exit_code=255)
    assert output.texts() == ["started"]
    [message] = output.texts("stderr")
    assert message.startswith("marten: ")
    assert f"host 'host' ({SSH_HOST}:22)" in message


@pytest.fixture
def job_control_host(tmp_path: Path) -> HostConfig:
    """The test server as a user whose login shell has job control enabled."""
    known_hosts = known_hosts_for(SHARED / "host_key.pub")
    return host_config(tmp_path, "jobs", known_hosts=known_hosts)


async def test_job_control_in_the_login_shell_keeps_the_exit_status(
    job_control_host: HostConfig,
) -> None:
    result, output = await run(job_control_host, "echo started; sleep 0.5; exit 3")
    assert result == ExecutionResult(exit_code=3)
    assert output.texts() == ["started"]


async def test_job_control_in_the_login_shell_still_times_out_the_command(
    job_control_host: HostConfig,
) -> None:
    result, output = await run(job_control_host, "echo $$; exec sleep 300", seconds=1.0)
    assert result == ExecutionResult(exit_code=-15, timed_out=True)
    [pid] = output.texts()
    assert await remote_pid_is_gone(job_control_host, pid)


async def test_sudo_passes_sigterm_on_to_the_command(host: HostConfig) -> None:
    result, output = await run(host, "sudo -n sleep 30", seconds=1.0)
    assert result.timed_out
    assert not marten_lines(output)


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("exec sudo -n /usr/local/bin/ignore-term 30", id="only-sudo"),
        pytest.param("sudo -n /usr/local/bin/ignore-term 30; echo unreachable", id="shell"),
    ],
)
async def test_a_command_that_survives_sigkill_is_reported(
    host: HostConfig, command: str, caplog: pytest.LogCaptureFixture
) -> None:
    result, output = await run(host, command, seconds=1.0, executor=fast(host, kill_grace=0.5))
    assert result.timed_out
    assert output.texts() == []
    [warning] = marten_lines(output)
    where = f"host 'host' ({SSH_HOST}:22)"
    assert warning.startswith(f"marten: the command may still be running on {where}: ")
    assert "could not stop process group" in warning
    assert "Operation not permitted" in warning
    assert "may still be running" in caplog.text


async def run_and_stop(
    host: HostConfig,
    command: str,
    *,
    executor: SshExecutor | None = None,
    stop_before_start: bool = False,
    ready: Callable[[Collector], Awaitable[None]] | None = None,
) -> tuple[ExecutionResult, Collector]:
    """Run ``command`` and request a stop once it has printed its first line and ``ready``
    has returned (or before it starts)."""
    request = ExecutionRequest(Path("/scripts/x"), command, {}, timeout=60)
    collector = Collector()
    if stop_before_start:
        request.stop.set()
    task = asyncio.create_task((executor or fast(host)).run(request, collector))
    if not stop_before_start:
        await asyncio.wait_for(collector.first_line.wait(), 20)
        if ready is not None:
            await ready(collector)
        request.stop.set()
    result = await asyncio.wait_for(task, 30)
    return result, collector


async def test_stop_terminates_the_remote_process_group(host: HostConfig) -> None:
    result, output = await run_and_stop(host, "sleep 300 & echo $!; sleep 300")
    assert result == ExecutionResult(exit_code=-15, stopped=True)
    [grandchild] = output.texts()
    assert not marten_lines(output)
    assert await remote_pid_is_gone(host, grandchild)


async def test_stop_kills_processes_ignoring_sigterm_after_the_grace_period(
    host: HostConfig,
) -> None:
    command = "trap '' TERM; sleep 300 & echo $!; sleep 300"
    result, output = await run_and_stop(host, command, executor=fast(host, kill_grace=0.5))
    assert result == ExecutionResult(exit_code=-9, stopped=True)
    [grandchild] = output.texts()
    assert not marten_lines(output)
    assert await remote_pid_is_gone(host, grandchild)


async def test_stopped_command_handling_sigterm_records_its_own_exit_status(
    host: HostConfig,
) -> None:
    command = "trap 'echo stopping; exit 0' TERM; echo ready; sleep 300 & wait"
    result, output = await run_and_stop(host, command)
    assert result == ExecutionResult(exit_code=0, stopped=True)
    assert output.texts() == ["ready", "stopping"]


async def test_stop_right_at_the_start_still_signals_the_group(host: HostConfig) -> None:
    # The stop comes before the command has reported its process group.
    command = "echo $$ > ~/stopped-at-start.pid; exec sleep 300"
    result, output = await run_and_stop(host, command, stop_before_start=True)
    assert result == ExecutionResult(exit_code=-15, stopped=True)
    assert not marten_lines(output)
    _, pid_file = await run(
        host, "cat ~/stopped-at-start.pid 2>/dev/null; rm -f ~/stopped-at-start.pid"
    )
    # No pid file: the signal came before the command got that far, so nothing is left.
    for pid in pid_file.texts():
        assert await remote_pid_is_gone(host, pid)


async def test_command_ending_on_its_own_before_a_stop_keeps_its_result(
    host: HostConfig,
) -> None:
    # The stop is requested before the start, but the command exits before it is signalled.
    result, output = await run_and_stop(host, "exit 3", stop_before_start=True)
    assert result == ExecutionResult(exit_code=3)
    assert not marten_lines(output)


async def test_a_stopped_command_that_survives_sigkill_is_reported(
    host: HostConfig, caplog: pytest.LogCaptureFixture
) -> None:
    command = "echo $$; exec sudo -n /usr/local/bin/ignore-term 37"

    async def root_sleep_running(output: Collector) -> None:
        """Wait until the command runs as root in its group, so the stop cannot reach it."""
        [pgid] = output.texts()
        check = f"pgrep -g {int(pgid)} -u root -x sleep >/dev/null && echo running || true"
        for _ in range(int(20 / POLL_INTERVAL)):
            _, found = await run(host, check)
            if found.texts() == ["running"]:
                return
            await asyncio.sleep(POLL_INTERVAL)
        pytest.fail("the command never ran as root")

    executor = fast(host, kill_grace=0.5)
    result, output = await run_and_stop(host, command, executor=executor, ready=root_sleep_running)
    assert result.stopped
    [warning] = marten_lines(output)
    assert "could not stop process group" in warning
    assert "Operation not permitted" in warning
    assert "may still be running" in caplog.text
