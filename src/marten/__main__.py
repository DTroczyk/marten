"""Command line entry point: ``python -m marten serve`` and ``python -m marten healthcheck``."""

import argparse
import logging
import sys
import urllib.error
import urllib.request
from collections.abc import Sequence

import uvicorn

from marten.config import ConfigurationError, Settings, load_settings
from marten.logging_setup import configure_logging
from marten.main import create_app

EXIT_CONFIGURATION_ERROR = 2
EXIT_UNHEALTHY = 1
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
    return parser


def _serve(args: argparse.Namespace, settings: Settings) -> int:
    logger.info("Starting Marten on %s:%d%s", args.host, args.port, settings.base_path or "/")
    if args.reload:
        uvicorn.run(
            "marten.main:create_app",
            factory=True,
            host=args.host,
            port=args.port,
            reload=True,
            log_config=None,
        )
    else:
        uvicorn.run(create_app(settings), host=args.host, port=args.port, log_config=None)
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


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, validate the configuration and run the requested command."""
    args = _parser().parse_args(argv)
    configure_logging()
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print(f"marten: {exc}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR
    if args.command == "healthcheck":
        return _healthcheck(args, settings)
    return _serve(args, settings)


if __name__ == "__main__":
    sys.exit(main())
