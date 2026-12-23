"""Stopping the real server (``python -m marten serve``) while a live-log stream is open.

uvicorn waits for open connections before the lifespan shutdown, which interrupts active
runs; an open stream must not hold that up (issue #101).
"""

import asyncio
import contextlib
import os
import signal
import socket
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from marten.db.engine import create_engine, database_url
from marten.db.models import Run, RunStatus
from tests.integration.test_auth import PASSWORD_HASH, sign_in
from tests.integration.test_run_pages import add_script

SHUTDOWN_BUDGET = 8.0
"""Seconds the stop may take: below Docker's default stop timeout of 10 s."""

STARTUP_TIMEOUT = 30.0


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


async def wait_healthy(client: httpx.AsyncClient, server: asyncio.subprocess.Process) -> None:
    async with asyncio.timeout(STARTUP_TIMEOUT):
        while server.returncode is None:
            try:
                if (await client.get("/health")).status_code == 200:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.1)
    raise AssertionError(f"the server exited with {server.returncode} during startup")


@asynccontextmanager
async def serving(tmp_path: Path) -> AsyncIterator[tuple[asyncio.subprocess.Process, str]]:
    """Start the server in a subprocess; yield it and its base URL. Killed if still running."""
    environment = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(tmp_path),
        "APP_PASSWORD_HASH": PASSWORD_HASH,
        "APP_SECRET_KEY": "s" * 40,
        "SCRIPTS_DIR": str(tmp_path / "scripts"),
        "DATA_DIR": str(tmp_path / "data"),
        "CONFIG_DIR": str(tmp_path / "config"),
    }
    port = free_port()
    server = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "marten",
        "serve",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        env=environment,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        yield server, f"http://127.0.0.1:{port}"
    except BaseException as exc:
        await stopped(server)
        assert server.stdout is not None
        output = (await server.stdout.read()).decode(errors="replace")
        exc.add_note(f"server output:\n{output}")
        raise
    finally:
        await stopped(server)


async def stopped(server: asyncio.subprocess.Process) -> None:
    """Kill ``server`` unless it has exited already, and reap it."""
    if server.returncode is None:
        server.kill()
    await server.wait()


def kill_group(pid_file: Path) -> None:
    """Kill the process group of the test script, in case the test failed before the stop."""
    with contextlib.suppress(FileNotFoundError, ValueError, ProcessLookupError):
        os.killpg(int(pid_file.read_text()), signal.SIGKILL)


async def run_row(data_dir: Path, run_id: int) -> Run:
    engine = create_engine(database_url(data_dir))
    try:
        async with async_sessionmaker(engine)() as session:
            run = await session.get(Run, run_id)
            assert run is not None
            return run
    finally:
        await engine.dispose()


async def test_stop_with_an_open_stream_interrupts_the_run_gracefully(tmp_path: Path) -> None:
    for name in ("scripts", "data", "config"):
        (tmp_path / name).mkdir()
    marker = tmp_path / "terminated"
    pid_file = tmp_path / "script.pid"
    add_script(
        tmp_path / "scripts",
        "long",
        f"echo $$ > {pid_file}\n"
        f"trap 'echo SIGTERM > {marker}; exit 0' TERM\n"
        "echo started\n"
        # Bounded, so that a failed test cannot leave it running for long.
        "for i in $(seq 300); do sleep 0.1; done\n",
    )
    try:
        await stop_with_an_open_stream(tmp_path, marker)
    finally:
        kill_group(pid_file)


async def stop_with_an_open_stream(tmp_path: Path, marker: Path) -> None:
    """Open a run's live log, stop the server and check the run was interrupted gracefully."""
    async with (
        serving(tmp_path) as (server, base_url),
        httpx.AsyncClient(base_url=base_url, timeout=10) as client,
    ):
        await wait_healthy(client, server)
        csrf_token = await sign_in(client)
        started = await client.post("/scripts/long/run", data={"csrf_token": csrf_token})
        assert started.status_code == 303
        run_path = started.headers["location"]
        run_id = int(run_path.rsplit("/", 1)[1])

        async with client.stream("GET", f"{run_path}/log/stream", timeout=None) as stream:
            chunks = stream.aiter_text()
            assert 'false, "started"]' in await anext(chunks)
            server.send_signal(signal.SIGTERM)
            async with asyncio.timeout(SHUTDOWN_BUDGET):
                rest = [chunk async for chunk in chunks]
                await server.wait()
        # The stream ended without ``end``: the run has not ended, only the server.
        assert "event: end" not in "".join(rest)

    assert server.stdout is not None
    output = (await server.stdout.read()).decode()
    # uvicorn raises the SIGTERM again after the graceful shutdown.
    assert server.returncode == -signal.SIGTERM, output
    assert "Interrupting 1 active run(s) for shutdown" in output
    assert "timeout graceful shutdown exceeded" not in output
    assert await asyncio.to_thread(marker.read_text) == "SIGTERM\n"
    run = await run_row(tmp_path / "data", run_id)
    assert run.status is RunStatus.INTERRUPTED
    assert run.finished_at is not None


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx must reach the local server directly, whatever proxy the environment sets."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
