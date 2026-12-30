"""The SSH executor: runs a host script's command on a configured host (spec §3, ADR 0004).

The host's key is pinned: it must be listed in the host's ``known_hosts`` file, and an
unknown or changed key refuses the connection. Only Marten's own key authenticates; the
SSH agent, passwords and ``~/.ssh/config`` are never used.

The remote command is ``run.command`` exactly as the owner wrote it, run by the remote
user's login shell. It gets ``RUN_ID``, ``RUN_TRIGGER`` and the ``PARAM_*`` variables as
``KEY=<shell-quoted value>`` prefixes; secrets and ``RUN_OUTPUT_DIR`` are never sent
(spec §4). The command starts in its own process group through ``setsid`` (util-linux on
the host). The new session reports its group id on stdout (a marker line the executor
removes), and the wrapper kills what is left of the group when the command exits, so
background processes end with the run like local ones. On timeout, a stop request or
shutdown the executor signals the group over a second channel of the same connection:
SIGTERM, then SIGKILL after the grace period. It then checks that the group has ended:
processes the SSH user may not signal (a command run through ``sudo``) survive, and the run
log says so. A stop that comes before the command has reported its group waits up to
:data:`GROUP_REPORT_TIMEOUT` (5 s) for it; if the group is still unknown then, only the
channel is closed, the command may keep running, and the run log says so. A stopped
command that has exited on its own by the time it is signalled keeps its real result.

Failing to connect (refused, unknown host key, rejected key) is a
:class:`~marten.runner.errors.RunStartError`, recorded like a local start failure. Losing
the connection during a run ends it with exit code 255, as ``ssh`` does.

asyncssh logs every channel's command (with the parameter values in it) at INFO level;
:func:`~marten.logging_setup.configure_logging` raises its logger to WARNING.
"""

import asyncio
import contextlib
import getpass
import logging
import re
import shlex
import signal
import uuid
from collections.abc import Mapping
from typing import cast

import asyncssh

from marten.runner.errors import RunStartError
from marten.runner.executor import (
    Ending,
    ExecutionRequest,
    ExecutionResult,
    LineCallback,
    wait_for_exit,
)
from marten.runner.hosts import HostConfig
from marten.runner.lines import MAX_LINE_BYTES, read_lines
from marten.runner.local import CANCEL_GRACE, DRAIN_TIMEOUT, KILL_GRACE
from marten.runner.output import Stream

CONNECT_TIMEOUT = 30.0
"""Seconds to establish the connection and log in."""

KEEPALIVE_INTERVAL = 30.0
"""Seconds between keepalive messages, so a vanished host ends the run."""

SIGNAL_TIMEOUT = 10.0
"""Seconds to wait for the ``kill`` command that signals the remote process group."""

GROUP_CHECK_ATTEMPTS = 10
GROUP_CHECK_INTERVAL = 0.2
"""How often and how long the host looks for processes left in a stopped run's group."""

GROUP_CHECK_TIMEOUT = 5.0
"""Seconds to wait for that check, connection included, before giving up on it."""

GROUP_REPORT_TIMEOUT = 5.0
"""Seconds a command stopped right after its start gets to report its process group; after
that only its channel is closed and the command may keep running."""

MAX_REASON_LENGTH = 200
"""Longest message from the host quoted in the warning about a group that is still running."""

SSH_ERROR_EXIT_CODE = 255
"""Exit code recorded when the connection is lost during a run (as ``ssh`` reports it)."""

REMOTE_VARIABLES = ("RUN_ID", "RUN_TRIGGER")
PARAM_PREFIX = "PARAM_"
"""A host run gets only these variables and the ``PARAM_*`` ones (spec §4)."""

MAX_REMOTE_COMMAND_BYTES = 120 * 1024
"""Longest command sent to a host: the remote shell gets it as one argument, and Linux limits
a single argument to 128 KiB. Shell quoting can make parameter values several times longer."""
GROUP_MARKER = "__MARTEN_PGID__"
"""Start of the stdout line that reports the remote process group; never shown."""

_VARIABLE_NAME_RE = re.compile(r"[A-Z_][A-Z0-9_]*")
_PGID_RE = re.compile(r"[0-9]+")

type _Readers = asyncio.Future[tuple[None, None]]

logger = logging.getLogger(__name__)


def remote_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """The variables of a run's environment that are sent to the host.

    Only ``RUN_ID``, ``RUN_TRIGGER`` and ``PARAM_*``: secrets, ``RUN_OUTPUT_DIR`` and the
    container's own variables never leave the app.
    """
    return {
        name: value
        for name, value in environment.items()
        if name in REMOTE_VARIABLES or name.startswith(PARAM_PREFIX)
    }


def build_remote_command(command: str, environment: Mapping[str, str], marker: str) -> str:
    """The command line sent to the host for ``run.command`` with ``environment``.

    Every value is quoted with :func:`shlex.quote`, so the remote shell receives it
    unchanged. ``command`` is passed as one quoted argument to the login shell
    (``$SHELL -c``), which interprets it exactly once, as ``ssh host '<command>'`` would.
    The new session itself prints ``<marker> <pgid>`` (its own ``$$``) on stdout before
    the command starts, then ``exec``s the command, so the reported id is the group the
    command runs in.

    Job control is switched off first (``set +m``), whatever the user's shell startup
    files enable: a background job then stays in the wrapper's process group, so it is not
    a group leader and ``setsid`` does not need to fork. ``$!`` is therefore the new
    group's id, which the wrapper kills when the command has exited. ``setsid -w`` keeps
    the exit status right even if ``setsid`` forked anyway.
    """
    assignments: list[str] = []
    for name, value in environment.items():
        if not _VARIABLE_NAME_RE.fullmatch(name):
            msg = f"{name!r} is not a valid variable name"
            raise ValueError(msg)
        assignments.append(f"{name}={shlex.quote(value)}")
    if not re.fullmatch(r"\w+", marker, re.ASCII):
        msg = "the marker must consist of letters, digits and underscores"
        raise ValueError(msg)
    session = f'echo "{marker} $$"; exec "${{SHELL:-/bin/sh}}" -c "$1"'
    start = " ".join(
        [
            *assignments,
            'setsid -w "${SHELL:-/bin/sh}" -c',
            shlex.quote(session),
            "sh",
            shlex.quote(command),
        ]
    )
    return (
        f"set +m; {start} & pid=$!; "
        'wait "$pid"; status=$?; '
        'kill -s KILL -- "-$pid" 2>/dev/null; '
        'exit "$status"'
    )


def build_group_check(
    pgid: int, attempts: int = GROUP_CHECK_ATTEMPTS, interval: float = GROUP_CHECK_INTERVAL
) -> str:
    """The command that checks on the host whether process group ``pgid`` has ended.

    It exits 0 once ``kill -s 0`` finds no process in the group. Otherwise it exits 1 and
    prints why: at once if the group holds only processes the SSH user may not signal
    (e.g. started through ``sudo``), else after ``attempts`` tries ``interval`` seconds
    apart (processes that SIGKILL has not ended yet). ``LC_ALL=C`` keeps the shell's error
    message comparable; zsh writes it in lower case. ``--`` is needed by dash, which takes
    a negative pid for an option without it. busybox ash refuses ``--``, but it is not a
    supported login shell (``sh``, ``bash``, ``dash``, ``zsh``), and its ``setsid`` has no
    ``-w``.
    """
    if pgid <= 1:
        msg = "the process group must be a positive number other than 1"
        raise ValueError(msg)
    return (
        "LC_ALL=C; export LC_ALL; i=0; "
        f"while [ $i -lt {int(attempts)} ]; do "
        f"if ! out=$(kill -s 0 -- -{int(pgid)} 2>&1); then "
        'case $out in *[Nn]"o such process"*) exit 0;; esac; '
        'printf "%s\\n" "$out"; exit 1; '
        "fi; "
        f"i=$((i + 1)); sleep {float(interval)}; "
        "done; "
        "echo 'processes are still running after SIGKILL'; exit 1"
    )


def _last_line(output: object) -> str:
    """The last non-empty line of a remote command's text output, or ``""``."""
    if not isinstance(output, str):
        return ""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def recorded_exit_code(status: int) -> int:
    """The exit code recorded for a remote exit ``status``, as for a local process.

    A shell reports a command killed by signal n as 128+n; it is recorded as -n.
    """
    if 128 < status < 128 + signal.NSIG:
        return -(status - 128)
    return status


def _check_local_user_name(where: str) -> None:
    """Raise :class:`RunStartError` if the app's own user name is unknown.

    asyncssh needs it even when ``SSH_USER`` is set; a container started with a user id
    that has no passwd entry and no ``USER`` variable has none.
    """
    try:
        getpass.getuser()
    except (KeyError, OSError):  # Python 3.13 raises OSError instead of KeyError
        msg = f"cannot connect to {where}: the app's user name is unknown (set USER)"
        raise RunStartError(msg) from None


class _RemoteProcess(asyncssh.SSHClientProcess[bytes]):
    """An asyncssh process that also signals when the remote command has exited.

    ``wait`` would wait until the channel closes, which a process that left the group
    can delay as long as it keeps the output open.
    """

    def __init__(self) -> None:
        super().__init__()
        self.exited = asyncio.Event()

    def exit_status_received(self, status: int) -> None:
        """The command exited."""
        self.exited.set()

    def exit_signal_received(self, signal: str, core_dumped: bool, msg: str, lang: str) -> None:
        """The command was killed by a signal."""
        self.exited.set()

    def connection_lost(self, exc: Exception | None) -> None:
        """The channel closed; no exit status will follow."""
        super().connection_lost(exc)
        self.exited.set()


class _GroupMarker:
    """Passes stdout lines on, except the first one reporting the remote process group."""

    def __init__(self, marker: str, on_line: LineCallback) -> None:
        self._prefix = f"{marker} "
        self._on_line = on_line
        self.pgid: int | None = None
        self.reported = asyncio.Event()
        """Set once the group is known."""

    async def __call__(self, stream: Stream, text: str) -> None:
        if self.pgid is None and text.startswith(self._prefix):
            value = text.removeprefix(self._prefix)
            # Group 1 would be "every process of the user": never accept it.
            if _PGID_RE.fullmatch(value) and int(value) > 1:
                self.pgid = int(value)
                self.reported.set()
                return
        await self._on_line(stream, text)


class SshExecutor:
    """Runs host scripts on one configured host over SSH.

    ``kill_grace``, ``cancel_grace`` and ``drain_timeout`` mean the same as for
    :class:`~marten.runner.local.LocalExecutor`; tests shorten them.
    """

    def __init__(
        self,
        host: HostConfig,
        *,
        kill_grace: float = KILL_GRACE,
        cancel_grace: float = CANCEL_GRACE,
        drain_timeout: float = DRAIN_TIMEOUT,
        connect_timeout: float = CONNECT_TIMEOUT,
        max_line_bytes: int = MAX_LINE_BYTES,
    ) -> None:
        self._host = host
        self._kill_grace = kill_grace
        self._cancel_grace = cancel_grace
        self._drain_timeout = drain_timeout
        self._connect_timeout = connect_timeout
        self._max_line_bytes = max_line_bytes

    @property
    def _where(self) -> str:
        host = self._host
        return f"host {host.name!r} ({host.address}:{host.port})"

    async def run(self, request: ExecutionRequest, on_line: LineCallback) -> ExecutionResult:
        """Run ``run.command`` on the host, stream its output and return how it ended.

        Raises :class:`RunStartError` if the command with its parameters is too long for
        the host, the host cannot be reached, its key is not the pinned one, it rejects
        Marten's key or the command cannot be started.
        """
        marker = f"{GROUP_MARKER}{uuid.uuid4().hex}"
        environment = remote_environment(request.environment)
        command = build_remote_command(request.command, environment, marker)
        if len(command.encode("utf-8", "surrogatepass")) > MAX_REMOTE_COMMAND_BYTES:
            msg = (
                "parameters too long for a remote run: the command sent to the host must not"
                f" be longer than {MAX_REMOTE_COMMAND_BYTES // 1024} KiB"
            )
            raise RunStartError(msg)
        connection = await self._connect()
        try:
            process = await self._start(connection, command)
            try:
                return await self._follow(connection, process, marker, request, on_line)
            except (asyncssh.Error, OSError) as exc:
                # A reset transport surfaces from the readers as a plain OSError.
                await on_line("stderr", f"marten: lost the connection to {self._where}: {exc}")
                return ExecutionResult(exit_code=SSH_ERROR_EXIT_CODE)
            finally:
                process.close()
        finally:
            connection.close()
            await connection.wait_closed()

    def _load_identity(self) -> tuple[asyncssh.SSHKey, asyncssh.SSHKnownHosts]:
        """Marten's client key and the pinned host keys, read at every run."""
        host = self._host
        try:
            client_key = asyncssh.import_private_key(host.key_path.read_bytes())
        except OSError as exc:
            msg = f"cannot read the SSH client key of {self._where}: {exc.strerror}"
            raise RunStartError(msg) from None
        except ValueError:
            msg = f"the SSH client key of {self._where} is not an unencrypted private key"
            raise RunStartError(msg) from None
        try:
            known_hosts = asyncssh.import_known_hosts(host.known_hosts_path.read_text())
        except OSError as exc:
            msg = f"cannot read the known_hosts file of {self._where}: {exc.strerror}"
            raise RunStartError(msg) from None
        except ValueError:
            msg = f"the known_hosts file of {self._where} is not valid"
            raise RunStartError(msg) from None
        _check_local_user_name(self._where)
        return client_key, known_hosts

    async def _connect(self) -> asyncssh.SSHClientConnection:
        """Open an authenticated connection; raises :class:`RunStartError` on failure."""
        client_key, known_hosts = await asyncio.to_thread(self._load_identity)
        host = self._host
        try:
            return await asyncssh.connect(
                host.address,
                host.port,
                username=host.user if host.user is not None else (),
                known_hosts=known_hosts,
                client_keys=[client_key],
                config=None,
                agent_path=None,
                password_auth=False,
                kbdint_auth=False,
                gss_auth=False,
                gss_kex=False,
                host_based_auth=False,
                connect_timeout=self._connect_timeout,
                keepalive_interval=KEEPALIVE_INTERVAL,
            )
        except asyncssh.HostKeyNotVerifiable:
            msg = (
                f"the host key of {self._where} is not in its known_hosts file or has "
                "changed; the connection was refused"
            )
        except asyncssh.PermissionDenied:
            msg = f"{self._where} did not accept Marten's SSH key"
        except asyncssh.Error as exc:
            msg = f"SSH connection to {self._where} failed: {exc.reason}"
        except TimeoutError:
            msg = f"connecting to {self._where} timed out"
        except ValueError:
            msg = f"invalid SSH settings for {self._where}"
        except OSError as exc:
            msg = f"cannot connect to {self._where}: {exc.strerror or exc}"
        raise RunStartError(msg) from None

    async def _start(
        self, connection: asyncssh.SSHClientConnection, command: str
    ) -> _RemoteProcess:
        """Start ``command`` on a new channel without a terminal and with empty stdin."""
        try:
            _, session = await connection.create_session(_RemoteProcess, command, encoding=None)
            process = cast(_RemoteProcess, session)
            await process.redirect(stdin=asyncssh.DEVNULL)
        except asyncssh.Error as exc:
            msg = f"cannot start the command on {self._where}: {exc.reason}"
            raise RunStartError(msg) from None
        return process

    async def _follow(
        self,
        connection: asyncssh.SSHClientConnection,
        process: _RemoteProcess,
        marker: str,
        request: ExecutionRequest,
        on_line: LineCallback,
    ) -> ExecutionResult:
        """Stream the output, enforce the timeout, act on a stop request and return how the
        command ended."""
        group = _GroupMarker(marker, on_line)
        limit = self._max_line_bytes
        readers = asyncio.gather(
            read_lines(process.stdout, "stdout", group, max_line_bytes=limit),
            read_lines(process.stderr, "stderr", on_line, max_line_bytes=limit),
        )
        try:
            try:
                ending, terminated_exit_code = await self._wait(
                    connection, process, group, readers, request, on_line
                )
                await self._drain(readers)
            except BaseException:
                readers.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await readers
                raise
        except BaseException:
            # Cancelled (shutdown), connection lost or an output callback failed.
            await self._terminate(connection, process, group.pgid, self._cancel_grace, on_line)
            raise
        if terminated_exit_code is not None:
            return ExecutionResult(
                exit_code=terminated_exit_code,
                timed_out=ending is Ending.TIMED_OUT,
                stopped=ending is Ending.STOPPED,
            )
        exit_code = process.returncode
        if exit_code is None:
            await on_line(
                "stderr",
                f"marten: the connection to {self._where} closed before the command exited",
            )
            exit_code = SSH_ERROR_EXIT_CODE
        return ExecutionResult(exit_code=exit_code)

    async def _wait(
        self,
        connection: asyncssh.SSHClientConnection,
        process: _RemoteProcess,
        group: _GroupMarker,
        readers: _Readers,
        request: ExecutionRequest,
        on_line: LineCallback,
    ) -> tuple[Ending, int | None]:
        """Wait for the command to exit, terminating it on timeout or a stop request.

        Returns why the wait ended and, if the command was terminated, its exit code: the
        status the command reported (see :func:`recorded_exit_code`), or the fallback of
        :meth:`_terminate` if none arrived. A stopped command that turns out to have ended
        on its own before the signal reached it counts as exited, so its real result is
        kept (ADR 0011). A failing output reader raises its error at once
        (see :func:`wait_for_exit`).
        """
        exited = asyncio.create_task(process.exited.wait())
        try:
            ending = await wait_for_exit(exited, readers, request.timeout, request.stop)
        finally:
            exited.cancel()
        if ending is Ending.EXITED:
            return ending, None
        if ending is Ending.STOPPED:
            if group.pgid is None:
                await self._await_group(process, group)
            if process.exited.is_set():
                # The command ended on its own before the stop reached it: keep its result.
                return Ending.EXITED, None
        fallback, reached = await self._terminate(
            connection, process, group.pgid, self._kill_grace, on_line
        )
        if ending is Ending.STOPPED and not reached:
            return Ending.EXITED, None
        status = process.returncode
        return ending, fallback if status is None else recorded_exit_code(status)

    async def _terminate(
        self,
        connection: asyncssh.SSHClientConnection,
        process: _RemoteProcess,
        pgid: int | None,
        grace: float,
        on_line: LineCallback,
    ) -> tuple[int, bool]:
        """SIGTERM the remote group, SIGKILL it after ``grace`` seconds.

        Returns the exit code to record if the command reports no status (the negative
        number of the last signal sent, or 255 if the group was never reported and only
        the channel was closed: the command may then still be running on the host), and
        whether the command was still running when it was signalled (``False`` if it had
        exited, or SIGTERM found its group gone).

        Afterwards the host is asked whether anything is left in the group (see
        :meth:`_check_group`); processes the SSH user may not signal, such as a command
        run through ``sudo``, survive the signals and are reported.
        """
        if process.exited.is_set():
            return -signal.SIGTERM, False
        if pgid is None:
            logger.warning(
                "The remote process group of a run on host %r is not known; closing the "
                "channel without signalling the command",
                self._host.name,
            )
            # The callback may be what failed; the warning above is logged either way.
            with contextlib.suppress(Exception):
                await on_line(
                    "stderr",
                    f"marten: the process group of the command on {self._where} was never "
                    "reported; the channel was closed, but the command may still be running "
                    "there",
                )
            process.close()
            return SSH_ERROR_EXIT_CODE, True
        reached, failure = await self._signal(connection, pgid, signal.SIGTERM)
        if await self._exits_within(process, grace):
            exit_code = -signal.SIGTERM
        else:
            _, kill_failure = await self._signal(connection, pgid, signal.SIGKILL)
            failure = kill_failure or failure
            if not await self._exits_within(process, self._drain_timeout):
                process.close()
            exit_code = -signal.SIGKILL
        await self._check_group(connection, pgid, failure, on_line)
        return exit_code, reached

    async def _signal(
        self, connection: asyncssh.SSHClientConnection, pgid: int, signum: signal.Signals
    ) -> tuple[bool, str | None]:
        """Send ``signum`` to the remote process group over a new channel.

        Returns whether the group may still have existed (``False`` only when ``kill``
        found no such process) and the host's error message if ``kill`` failed for another
        reason than the group having ended already, else ``None``.
        """
        name = signum.name.removeprefix("SIG")
        try:
            result = await asyncio.wait_for(
                connection.run(
                    f"LC_ALL=C; export LC_ALL; kill -s {name} -- -{pgid}",
                    stdin=asyncssh.DEVNULL,
                ),
                SIGNAL_TIMEOUT,
            )
        except (asyncssh.Error, OSError):
            logger.warning(
                "Could not send SIG%s to a run's processes on host %r", name, self._host.name
            )
            return True, None
        message = _last_line(result.stderr)
        if result.exit_status == 0:
            return True, None
        if "no such process" in message.lower():
            return False, None
        return True, message or f"kill exited with status {result.exit_status}"

    async def _check_group(
        self,
        connection: asyncssh.SSHClientConnection,
        pgid: int,
        failure: str | None,
        on_line: LineCallback,
    ) -> None:
        """Warn, in the app log and the run log, if process group ``pgid`` is still running.

        The check takes at most :data:`GROUP_CHECK_TIMEOUT` seconds. If it cannot be made,
        a ``kill`` that failed (``failure``) is reported instead.
        """
        try:
            result = await asyncio.wait_for(
                connection.run(build_group_check(pgid), stdin=asyncssh.DEVNULL),
                GROUP_CHECK_TIMEOUT,
            )
        except (asyncssh.Error, OSError):
            reason = failure
        else:
            if result.exit_status == 0:
                return
            reason = _last_line(result.stdout) or failure
        if reason is None:
            return
        reason = reason[:MAX_REASON_LENGTH]
        logger.warning(
            "The command of a run on host %r may still be running there: could not stop "
            "process group %d (%s)",
            self._host.name,
            pgid,
            reason,
        )
        # The callback may be what failed; the warning above is logged either way.
        with contextlib.suppress(Exception):
            await on_line(
                "stderr",
                f"marten: the command may still be running on {self._where}: could not "
                f"stop process group {pgid} ({reason})",
            )

    @staticmethod
    async def _await_group(process: _RemoteProcess, group: _GroupMarker) -> None:
        """Wait up to :data:`GROUP_REPORT_TIMEOUT` seconds for the command to report its
        process group or exit.

        A stop can come right after the start, before the group is known; without it the
        command could not be signalled, only its channel closed.
        """
        waits = {
            asyncio.create_task(group.reported.wait()),
            asyncio.create_task(process.exited.wait()),
        }
        try:
            await asyncio.wait(
                waits, timeout=GROUP_REPORT_TIMEOUT, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in waits:
                task.cancel()

    @staticmethod
    async def _exits_within(process: _RemoteProcess, seconds: float) -> bool:
        """Whether the remote command exits within ``seconds``."""
        try:
            await asyncio.wait_for(process.exited.wait(), seconds)
        except TimeoutError:
            return False
        return True

    async def _drain(self, readers: _Readers) -> None:
        """Finish reading output; give up if it stays open after the command exited."""
        try:
            await asyncio.wait_for(readers, self._drain_timeout)
        except TimeoutError:
            logger.warning(
                "Output still open %.0f s after the run on host %r ended (a process left "
                "the run's process group); the rest of its output is not read",
                self._drain_timeout,
                self._host.name,
            )
