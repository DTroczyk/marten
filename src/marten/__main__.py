"""Command line entry point: ``python -m marten serve``, ``healthcheck`` and ``hash-password``."""

import argparse
import contextlib
import getpass
import logging
import socket
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

import uvicorn
from fastapi import FastAPI

from marten.auth.passwords import hash_password
from marten.config import ConfigurationError, Settings, load_settings
from marten.db.data_dir import check_data_dir_writable
from marten.logging_setup import configure_logging
from marten.main import begin_shutdown, create_app

EXIT_CONFIGURATION_ERROR = 2
EXIT_UNHEALTHY = 1
EXIT_INVALID_INPUT = 1
EXIT_STARTUP_FAILURE = 3
"""As uvicorn exits when the server cannot start."""
DEFAULT_PORT = 8000
HEALTHCHECK_TIMEOUT_SECONDS = 5
HTTP_OK = 200
GRACEFUL_SHUTDOWN_TIMEOUT = 2
"""Seconds the server waits for open requests at shutdown before it cancels them.

Live-log streams end at once (:func:`~marten.main.begin_shutdown`); this bounds any other
request, so the active runs are interrupted well within Docker's stop timeout.
"""

logger = logging.getLogger("marten")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="marten", description="Marten script panel")
    commands = parser.add_subparsers(dest="command", required=True)

    serve = commands.add_parser("serve", help="run the web server")
    # Inside the container the app must listen on all interfaces; the port is published by Docker.
    serve.add_argument("--host", default="0.0.0.0", help="bind address (default: 0.0.0.0)")  # noqa: S104
    serve.add_argument("--port", type=int, default=DEFAULT_PORT, help="port (default: 8000)")
    serve.add_argument("--reload", action="store_true", help="reload on code changes (development)")

    check = commands.add_parser("healthcheck", help="exit 0 when the local server is healthy")
    check.add_argument("--port", type=int, default=DEFAULT_PORT, help="port (default: 8000)")

    hasher = commands.add_parser("hash-password", help="print an argon2 hash for APP_PASSWORD_HASH")
    hasher.add_argument(
        "--stdin", action="store_true", help="read the password from one line of standard input"
    )
    return parser


class _Server(uvicorn.Server):
    """A uvicorn server that tells the app when shutdown starts (see :func:`begin_shutdown`).

    uvicorn waits for open connections before it runs the lifespan shutdown, so the app has
    to end its long-lived responses as soon as the server stops accepting connections.
    """

    def __init__(self, config: uvicorn.Config, app: FastAPI) -> None:
        super().__init__(config)
        self._app = app

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        begin_shutdown(self._app)
        await super().shutdown(sockets)


def _serve(args: argparse.Namespace, settings: Settings) -> int:
    # Checked before the app opens the database, so a DATA_DIR the app user cannot write to
    # is a clear configuration error instead of a database traceback at startup.
    check_data_dir_writable(settings.data_dir)
    # uvicorn would rewrite the client address and scheme from X-Forwarded-* of peers in its
    # own FORWARDED_ALLOW_IPS (127.0.0.1 by default); Marten applies TRUSTED_PROXIES itself.
    logger.info("Starting Marten on %s:%d%s", args.host, args.port, settings.base_path or "/")
    if args.reload:
        # Development only: open live-log streams are not told about the shutdown here, so
        # the bounded graceful shutdown alone ends them.
        uvicorn.run(
            "marten.main:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=True,
            log_config=None,
            proxy_headers=False,
            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
        )
        return 0
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host=args.host,
        port=args.port,
        log_config=None,
        proxy_headers=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_TIMEOUT,
    )
    server = _Server(config, app)
    # Like uvicorn.run: Ctrl+C ends the server quietly; SIGTERM is raised again after the
    # graceful shutdown, so the process ends as killed by it.
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    return 0 if server.started else EXIT_STARTUP_FAILURE


def _healthcheck(args: argparse.Namespace, settings: Settings) -> int:
    url = f"http://127.0.0.1:{args.port}{settings.base_path}/health"
    try:
        with urllib.request.urlopen(url, timeout=HEALTHCHECK_TIMEOUT_SECONDS) as response:
            healthy = response.status == HTTP_OK
    except (urllib.error.URLError, TimeoutError) as exc:
        print(f"marten: unhealthy: {exc}", file=sys.stderr)
        return EXIT_UNHEALTHY
    return 0 if healthy else EXIT_UNHEALTHY


def _read_password(from_stdin: bool) -> str | None:
    """Read the password once from stdin, or twice from the terminal; ``None`` on mismatch."""
    if from_stdin:
        return sys.stdin.readline().rstrip("\r\n")
    password = getpass.getpass("Password: ")
    if getpass.getpass("Repeat password: ") != password:
        return None
    return password


def _hash_password(args: argparse.Namespace) -> int:
    password = _read_password(args.stdin)
    if password is None:
        print("marten: the passwords do not match", file=sys.stderr)
        return EXIT_INVALID_INPUT
    if not password:
        print("marten: the password must not be empty", file=sys.stderr)
        return EXIT_INVALID_INPUT
    print(hash_password(password))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, validate the configuration and run the requested command."""
    args = _parser().parse_args(argv)
    if args.command == "hash-password":
        # Needs no settings: it is used to produce them.
        return _hash_password(args)
    configure_logging()
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print(f"marten: {exc}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR
    if args.command == "healthcheck":
        return _healthcheck(args, settings)
    try:
        return _serve(args, settings)
    except ConfigurationError as exc:
        print(f"marten: {exc}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR


if __name__ == "__main__":
    sys.exit(main())
