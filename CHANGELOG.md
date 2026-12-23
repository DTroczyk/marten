# Changelog

All notable changes to Marten are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, minor versions may contain breaking changes; they are called out here.

## [Unreleased]

### Fixed

- An open live-log page no longer blocks stopping the container: live-log streams end when the shutdown starts, so active runs are interrupted gracefully (SIGTERM, then SIGKILL after 3 s) instead of the container being killed after 10 s. The example `compose.yaml` sets `stop_grace_period: 1m` to leave time for stopping host runs over SSH. The last buffered lines of a run's log are no longer lost when the shutdown interrupts a run while its log is being closed.
- A `script.yaml` with an impossible date, an integer with more than 4300 digits, a huge `timeout` or a YAML alias bomb no longer stops discovery or startup: the script is listed with an error. A huge `SESSION_MAX_AGE` is a normal configuration error, and a script list reload that fails is retried on the next check ([#103](https://github.com/DTroczyk/marten/issues/103)).

## [0.1.0] - 2026-12-17

The first release: a working panel for running scripts on one server.

### Added

- **Scripts from `script.yaml`**: every folder in the scripts directory with a `script.yaml` is a script; manifests are validated (invalid ones are listed with their errors) and picked up without a restart. Reference: [docs/script-manifest.md](docs/script-manifest.md), JSON Schema in `docs/script-manifest.schema.json`.
- **Runs by hand** from a form generated from the manifest's parameters (text, textarea, number, checkbox, select), validated in the core, with secret values masked wherever parameters are shown; **run again** repeats a run with the same parameters.
- **Cron schedules and one-time runs** in the configured timezone, with skip or queue concurrency policies; the script page shows the next scheduled run, and pending one-time runs can be cancelled.
- **Local runs** inside the container (`.py` with `uv run --no-project`, `.sh` with `bash`) with a timeout (the whole process group is terminated, then killed) and per-script secrets from `secrets.env`, masked in logs and events.
- **Host runs over SSH** with a pinned host key (`known_hosts`) and the same timeout; host runs receive only `RUN_ID`, `RUN_TRIGGER` and `PARAM_*`, never secrets ([ADR 0010](docs/adr/0010-no-secrets-for-host-scripts-in-v1.md)). Setup: [docs/host-ssh-setup.md](docs/host-ssh-setup.md).
- **Run logs**: one log file per run, live view over Server-Sent Events, run history and run detail pages, retention of the last runs per script (`keep_runs`).
- **Events** through a dispatcher with pluggable sinks, Seq first ([docs/event-sinks.md](docs/event-sinks.md)).
- **Single-user login** with an argon2 password hash, signed session cookies, CSRF protection, login rate limiting and a size cap on public form posts; `BASE_PATH` and `TRUSTED_PROXIES` for reverse proxies.
- **English and Polish UI** through gettext catalogs; dates and numbers formatted for the active language.
- **SQLite database** migrated automatically at startup with Alembic; on shutdown, runs that have ended finish deleting old runs before the database is closed.
- **Container image** on GHCR (`ghcr.io/dtroczyk/marten:0.1.0`, `0.1`, `latest`), non-root with `PUID`/`PGID`, Docker secrets through `<NAME>_FILE`, a `/health` endpoint for health checks and `marten hash-password` to create the password hash ([ADR 0009](docs/adr/0009-image-distribution.md)). Installation: [README](README.md#installation).

[Unreleased]: https://github.com/DTroczyk/marten/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/DTroczyk/marten/releases/tag/v0.1.0
