"""Command line entry point: ``python -m marten serve``."""

import argparse
import logging
import sys
from collections.abc import Sequence

import uvicorn

from marten.config import ConfigurationError, load_settings
from marten.logging_setup import configure_logging
from marten.main import create_app

EXIT_CONFIGURATION_ERROR = 2

logger = logging.getLogger("marten")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="marten", description="Marten script panel")
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the web server")
    # Inside the container the app must listen on all interfaces; the port is published by Docker.
    serve.add_argument("--host", default="0.0.0.0", help="bind address (default: 0.0.0.0)")  # noqa: S104
    serve.add_argument("--port", type=int, default=8000, help="port (default: 8000)")
    serve.add_argument("--reload", action="store_true", help="reload on code changes (development)")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments, validate the configuration and run the requested command."""
    args = _parser().parse_args(argv)
    configure_logging()
    try:
        settings = load_settings()
    except ConfigurationError as exc:
        print(f"marten: {exc}", file=sys.stderr)
        return EXIT_CONFIGURATION_ERROR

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


if __name__ == "__main__":
    sys.exit(main())
