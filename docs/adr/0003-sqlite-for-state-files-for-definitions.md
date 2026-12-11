# 3. SQLite for state, files for definitions

Date: 2026-12-11

## Status

Accepted

## Context

Marten needs to store run history (status, timings, parameters), one-time scheduled runs and login attempts. It also needs script definitions: code, prompts and a manifest per script. Users want to edit scripts with their own tools, keep them in Git and back them up like any other files.

## Decision

- **Script definitions live in files**: one folder per script under `/scripts`, with a `script.yaml` manifest. The folder name is the script id. Nothing in the database is needed to reconstruct definitions (spec §2).
- **Runtime state lives in SQLite** (`/data/app.db`) via SQLAlchemy 2.0 async with aiosqlite, in WAL mode, with Alembic migrations that upgrade and downgrade.
- **Run logs and outputs are files** under `/data/runs/<script>/<run>/`, limited by retention.
- Timestamps are stored in UTC.

## Consequences

- Scripts can be edited, versioned and reviewed outside the app; the app reloads manifests when files change.
- Backups are three folders: `/scripts`, `/config`, `/data`.
- SQLite fits a single-instance app; PostgreSQL stays possible later because SQL outside `db/` must stay portable (ADR 0008).
