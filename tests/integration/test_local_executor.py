"""Tests for the local executor with real processes: output, exit codes, timeouts, kills."""

import asyncio
import ctypes
import os
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from marten.config import inherited_script_environment
from marten.hardening import PR_SET_DUMPABLE, make_process_undumpable
from marten.runner.errors import RunStartError
from marten.runner.executor import ExecutionRequest, ExecutionResult
from marten.runner.local import LocalExecutor
from marten.runner.output import Stream
from tests.processes import is_alive, wait_until_dead

FAST = LocalExecutor(kill_grace=1.0, cancel_grace=1.0, drain_timeout=2.0)


def base_environment(tmp_path: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "UV_CACHE_DIR": str(tmp_path / "uv-cache"),
    }


class Collector:
    def __init__(self) -> None:
        self.lines: list[tuple[Stream, str]] = []
        self.first_line = asyncio.Event()

    async def __call__(self, stream: Stream, text: str) -> None:
        self.lines.append((stream, text))
        self.first_line.set()

    def texts(self, stream: Stream = "stdout") -> list[str]:
        return [text for line_stream, text in self.lines if line_stream == stream]


async def run_script(
    tmp_path: Path,
    body: str,
    *,
    name: str = "run.sh",
    seconds: float = 10.0,
    environment: Mapping[str, str] | None = None,
    executor: LocalExecutor = FAST,
) -> tuple[ExecutionResult, Collector]:
    script_dir = tmp_path / "script"
    script_dir.mkdir(exist_ok=True)
    (script_dir / name).write_text(body)
    request = ExecutionRequest(
        script_dir=script_dir,
        command=name,
        environment=environment if environment is not None else base_environment(tmp_path),
        timeout=seconds,
    )
    collector = Collector()
    result = await executor.run(request, collector)
    return result, collector


async def test_successful_script_streams_lines(tmp_path: Path) -> None:
    result, output = await run_script(tmp_path, "echo one\necho two\nprintf 'no newline'\n")
    assert result == ExecutionResult(exit_code=0, timed_out=False)
    assert output.texts() == ["one", "two", "no newline"]


async def test_non_zero_exit_code_is_returned(tmp_path: Path) -> None:
    result, output = await run_script(tmp_path, "echo failing >&2\nexit 3\n")
    assert result == ExecutionResult(exit_code=3, timed_out=False)
    assert output.lines == [("stderr", "failing")]


async def test_stdout_and_stderr_keep_their_own_order(tmp_path: Path) -> None:
    body = "for i in 1 2 3; do echo out$i; echo err$i >&2; done\n"
    _, output = await run_script(tmp_path, body)
    assert output.texts("stdout") == ["out1", "out2", "out3"]
    assert output.texts("stderr") == ["err1", "err2", "err3"]


async def test_script_runs_in_its_folder_with_only_the_given_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("APP_SECRET_KEY", "sentinel-app-secret-value")
    environment = base_environment(tmp_path) | {"PARAM_NAME": "it's $(not) run"}
    _, output = await run_script(
        tmp_path, 'pwd\necho "$PARAM_NAME"\nenv\n', environment=environment
    )
    lines = output.texts()
    assert lines[0] == str((tmp_path / "script").resolve())
    assert lines[1] == "it's $(not) run"
    names = {line.partition("=")[0] for line in lines[2:]}
    # bash adds PWD, SHLVL and _ by itself.
    assert names <= set(environment) | {"PWD", "SHLVL", "_"}
    assert "sentinel-app-secret-value" not in "\n".join(lines)


async def test_python_scripts_run_with_uv(tmp_path: Path) -> None:
    body = "import os, sys\nprint('hello from python')\nprint(os.environ['PARAM_X'])\nsys.exit(4)\n"
    environment = base_environment(tmp_path) | {"PARAM_X": "x-value"}
    result, output = await run_script(tmp_path, body, name="main.py", environment=environment)
    assert output.texts() == ["hello from python", "x-value"]
    assert result.exit_code == 4


async def test_python_scripts_do_not_use_the_app_virtualenv_or_a_project(tmp_path: Path) -> None:
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    (script_dir / "pyproject.toml").write_text(
        '[project]\nname = "scripts"\nversion = "0"\ndependencies = ["not-a-real-package-xyz"]\n'
    )
    body = "import sys\nprint(sys.prefix)\n"
    environment = base_environment(tmp_path) | {"PATH": inherited_script_environment()["PATH"]}
    result, output = await run_script(tmp_path, body, name="main.py", environment=environment)
    assert result.exit_code == 0
    assert output.texts() != [sys.prefix]
    assert not (script_dir / ".venv").exists()


async def test_large_output_and_a_very_long_line(tmp_path: Path) -> None:
    body = "seq 1 20000\nhead -c 200000 /dev/zero | tr '\\0' a\necho\necho end\n"
    executor = LocalExecutor(max_line_bytes=65536)
    result, output = await run_script(tmp_path, body, executor=executor)
    assert result.exit_code == 0
    lines = output.texts()
    assert lines[:20000] == [str(number) for number in range(1, 20001)]
    pieces = lines[20000:-1]
    assert "".join(pieces) == "a" * 200000
    assert max(len(piece) for piece in pieces) == 65536
    assert lines[-1] == "end"


async def test_invalid_utf8_is_replaced(tmp_path: Path) -> None:
    _, output = await run_script(tmp_path, "printf '\\377ok\\n'\n")
    assert output.texts() == ["�ok"]


async def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    body = "sleep 300 &\necho $! > grandchild.pid\necho started\nsleep 300\n"
    result, output = await run_script(tmp_path, body, seconds=1.0)
    assert result.timed_out
    assert result.exit_code < 0
    assert output.texts() == ["started"]
    grandchild = int((tmp_path / "script" / "grandchild.pid").read_text())
    assert await wait_until_dead(grandchild)


async def test_processes_ignoring_sigterm_are_killed_after_the_grace_period(
    tmp_path: Path,
) -> None:
    body = "trap '' TERM\nsleep 300 &\necho $! > grandchild.pid\nsleep 300\n"
    executor = LocalExecutor(kill_grace=0.5)
    loop = asyncio.get_running_loop()
    started = loop.time()
    result, _ = await run_script(tmp_path, body, seconds=0.5, executor=executor)
    assert result.timed_out
    assert result.exit_code == -9
    assert loop.time() - started < 5
    grandchild = int((tmp_path / "script" / "grandchild.pid").read_text())
    assert await wait_until_dead(grandchild)


async def test_background_processes_end_with_the_run(tmp_path: Path) -> None:
    body = "sleep 300 &\necho $! > grandchild.pid\necho done\n"
    result, output = await run_script(tmp_path, body)
    assert result == ExecutionResult(exit_code=0, timed_out=False)
    assert output.texts() == ["done"]
    grandchild = int((tmp_path / "script" / "grandchild.pid").read_text())
    assert await wait_until_dead(grandchild)


async def test_output_of_a_process_that_left_the_group_stops_being_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    body = "setsid sleep 5 &\necho $! > escaped.pid\nsleep 0.5\necho done\n"
    executor = LocalExecutor(drain_timeout=0.5)
    result, output = await run_script(tmp_path, body, executor=executor)
    assert result.exit_code == 0
    assert output.texts() == ["done"]
    assert "Output still open" in caplog.text
    escaped = int((tmp_path / "script" / "escaped.pid").read_text())
    os.kill(escaped, 9)


async def test_cancelling_terminates_the_process_group(tmp_path: Path) -> None:
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    (script_dir / "run.sh").write_text("sleep 300 &\necho $! > child.pid\necho started\nwait\n")
    request = ExecutionRequest(script_dir, "run.sh", base_environment(tmp_path), timeout=60)
    collector = Collector()
    task = asyncio.create_task(FAST.run(request, collector))
    await asyncio.wait_for(collector.first_line.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await wait_until_dead(int((script_dir / "child.pid").read_text()))


async def test_failing_output_callback_terminates_the_process_at_once(tmp_path: Path) -> None:
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    (script_dir / "run.sh").write_text("echo $$ > main.pid\necho line\nsleep 300\n")
    request = ExecutionRequest(script_dir, "run.sh", base_environment(tmp_path), timeout=60)

    async def broken(stream: Stream, text: str) -> None:
        msg = "callback failed"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="callback failed"):
        await asyncio.wait_for(FAST.run(request, broken), 10)
    assert not is_alive(int((script_dir / "main.pid").read_text()))


async def test_missing_interpreter_is_a_start_error(tmp_path: Path) -> None:
    with pytest.raises(RunStartError, match="cannot start bash"):
        await run_script(tmp_path, "echo hi\n", environment={"PATH": str(tmp_path / "empty")})


async def test_command_escaping_the_script_folder_is_refused(tmp_path: Path) -> None:
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    outside = tmp_path / "outside.sh"
    outside.write_text("echo escaped\n")
    (script_dir / "run.sh").symlink_to(outside)
    request = ExecutionRequest(script_dir, "run.sh", base_environment(tmp_path), timeout=10)
    with pytest.raises(RunStartError, match="outside the script folder"):
        await FAST.run(request, Collector())


def set_dumpable(value: int) -> None:
    libc = ctypes.CDLL(None, use_errno=True)
    assert libc.prctl(PR_SET_DUMPABLE, value, 0, 0, 0) == 0


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="prctl exists only on Linux")
async def test_scripts_cannot_read_the_environment_of_an_undumpable_app(tmp_path: Path) -> None:
    body = "cat /proc/$PPID/environ >/dev/null 2>&1 && echo readable || echo denied\n"
    set_dumpable(1)
    try:
        _, before = await run_script(tmp_path, body)
        assert make_process_undumpable()
        _, after = await run_script(tmp_path, body)
    finally:
        set_dumpable(1)
    assert before.texts() == ["readable"]
    assert after.texts() == ["denied"]


async def test_script_closing_its_output_early_still_runs_to_the_end(tmp_path: Path) -> None:
    body = "echo before\nexec >&- 2>&-\nsleep 0.3\nexit 5\n"
    result, output = await run_script(tmp_path, body)
    assert result == ExecutionResult(exit_code=5, timed_out=False)
    assert output.texts() == ["before"]


async def run_and_stop(
    tmp_path: Path, body: str, *, executor: LocalExecutor = FAST
) -> tuple[ExecutionResult, Collector]:
    """Run ``body`` and request a stop once it has printed its first line."""
    script_dir = tmp_path / "script"
    script_dir.mkdir(exist_ok=True)
    (script_dir / "run.sh").write_text(body)
    request = ExecutionRequest(script_dir, "run.sh", base_environment(tmp_path), timeout=60)
    collector = Collector()
    task = asyncio.create_task(executor.run(request, collector))
    await asyncio.wait_for(collector.first_line.wait(), 10)
    request.stop.set()
    result = await asyncio.wait_for(task, 10)
    return result, collector


async def test_stop_terminates_the_whole_process_group(tmp_path: Path) -> None:
    body = "sleep 300 &\necho $! > grandchild.pid\necho started\nsleep 300\n"
    result, output = await run_and_stop(tmp_path, body)
    assert result == ExecutionResult(exit_code=-15, stopped=True)
    assert output.texts() == ["started"]
    grandchild = int((tmp_path / "script" / "grandchild.pid").read_text())
    assert await wait_until_dead(grandchild)


async def test_stop_kills_processes_ignoring_sigterm_after_the_grace_period(
    tmp_path: Path,
) -> None:
    body = "trap '' TERM\nsleep 300 &\necho $! > grandchild.pid\necho started\nsleep 300\n"
    result, _ = await run_and_stop(tmp_path, body, executor=LocalExecutor(kill_grace=0.5))
    assert result == ExecutionResult(exit_code=-9, stopped=True)
    grandchild = int((tmp_path / "script" / "grandchild.pid").read_text())
    assert await wait_until_dead(grandchild)


async def test_stopped_script_handling_sigterm_records_its_own_exit_status(
    tmp_path: Path,
) -> None:
    body = "trap 'echo stopping; exit 0' TERM\necho ready\nsleep 300 &\nwait\n"
    result, output = await run_and_stop(tmp_path, body)
    assert result == ExecutionResult(exit_code=0, stopped=True)
    assert output.texts() == ["ready", "stopping"]


async def test_stop_requested_before_the_start_ends_the_process_at_once(tmp_path: Path) -> None:
    script_dir = tmp_path / "script"
    script_dir.mkdir()
    (script_dir / "run.sh").write_text("sleep 300\n")
    request = ExecutionRequest(script_dir, "run.sh", base_environment(tmp_path), timeout=60)
    request.stop.set()
    result = await asyncio.wait_for(FAST.run(request, Collector()), 10)
    assert result.stopped
    assert not result.timed_out
    assert result.exit_code < 0
