#!/usr/bin/env sh
# Run every check that `make check` and CI require. Fails on the first error.
set -eu

uv sync --locked
uv run --no-sync ruff check .
uv run --no-sync ruff format --check .
uv run --no-sync mypy
uv run --no-sync python tools/check_catalogs.py
uv run --no-sync pybabel -q compile -d src/marten/locales -D messages
uv run --no-sync coverage run -m pytest
uv run --no-sync coverage report
sh tools/check_coverage.sh --without-ssh
