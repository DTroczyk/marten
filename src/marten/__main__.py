"""Command line entry point: ``python -m marten serve``, ``healthcheck`` and ``hash-password``."""

import argparse
import getpass
import logging
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

import uvicorn

from marten.auth.passwords import hash_password
from marten.config import ConfigurationError, Settings, load_settings
from marten.logging_setup import configure_logging
from marten.main import create_app

EXIT_CONFIGURATION_ERROR = 2
EXIT_UNHEALTHY = 1
EXIT_INVALID_INPUT = 1
DEFAULT_PORT = 8000
HEALTHCHECK_TIMEOUT_SECONDS = 5
HTTP_OK = 200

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


def _serve(args: argparse.Namespace, settings: Settings) -> int:
    # uvicorn would rewrite the client address and scheme from X-Forwarded-* of peers in its
    # own FORWARDED_ALLOW_IPS (127.0.0.1 by default); Marten applies TRUSTED_PROXIES itself.
    logger.info("Starting Marten on %s:%d%s", args.host, args.port, settings.base_path or "/")
    if args.reload:
        uvicorn.run(
            "marten.main:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=True,
            log_config=None,
            proxy_headers=False,
        )
    else:
        uvicorn.run(
            create_app(settings),
            host=args.host,
            port=args.port,
            log_config=None,
            proxy_headers=False,
        )
    return 0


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
