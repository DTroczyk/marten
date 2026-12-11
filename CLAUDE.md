# CLAUDE.md

Guidance for Claude Code when working in this repository. Read this file fully at the start of every session.

## What this project is

Marten is a lightweight, self-hosted web panel for running Python and shell scripts: manually (with parameters), on a cron schedule or once at a given time. Scripts run either inside the app container or on the Docker host over SSH. Every run can be reported to a central logging system through pluggable event sinks ([Seq](https://datalust.co/seq) first), and the last few runs' logs are kept in the panel.

The project is run like a commercial product from day one, even though its first user is its maintainer.

- Full specification: `docs/spec.md`
- Milestones and issues with acceptance criteria: `docs/roadmap.md`
- Architecture decisions: `docs/adr/`

When the spec and an issue disagree, stop and ask. Do not guess.

> The project is called **Marten**. The Python package, the repository and the image are named `marten`.

## Language

Everything in the repository is in **English**: code, comments, docstrings, commit messages, branch names, PR titles and descriptions, issues, docs, UI strings. (The maintainer may talk to you in Polish; reply in Polish, but write repository content in English.)

The UI itself is multilingual (spec §10): UI strings are written in English in the source and translated through gettext catalogs. Polish UI text lives only in the catalog `src/marten/locales/pl/`, never in templates or code.

## Stack

| Area | Choice |
| --- | --- |
| Language | Python 3.12+ |
| Packaging | uv (`pyproject.toml` + `uv.lock`) |
| Web | FastAPI (python-multipart for forms), Jinja2 templates, htmx, minimal CSS (Pico.css, vendored), no JS build step |
| Auth | argon2-cffi (password hashes), itsdangerous (signed session cookies) |
| Live logs | Server-Sent Events |
| i18n | gettext catalogs via Babel, Jinja2 i18n extension |
| Database | SQLite via SQLAlchemy 2.0 (async, aiosqlite) + Alembic |
| Settings | pydantic-settings (with `<NAME>_FILE` for secrets); `script.yaml` parsed with PyYAML (`safe_load`) and modelled with Pydantic v2 |
| Scheduling | croniter + own asyncio loop (no APScheduler) |
| SSH | asyncssh |
| ASGI server | uvicorn |
| Notifications | Apprise (M2) |
| Lint / format | ruff |
| Types | mypy `--strict` |
| Tests | pytest, pytest-asyncio, coverage, httpx (test client; also the HTTP client of the Seq sink); Playwright for e2e (M3) |
| Container | multi-stage Dockerfile, non-root user, docker compose |

Do not add dependencies that are not listed here without asking the maintainer first. Explain why the dependency is needed and what the alternative is.

## Repository layout

```
src/marten/
  main.py         # FastAPI app factory, lifespan (starts scheduler)
  config.py       # Settings (pydantic-settings)
  auth/           # login, sessions, CSRF, rate limiting
  web/            # routes, templates, static, language resolution
  locales/        # gettext catalogs: <lang>/LC_MESSAGES/messages.po
  manifest/       # script.yaml model, discovery, validation, JSON Schema
  scheduler/      # cron + one-time runs
  runner/         # local.py, ssh.py, process control, environment
  logs/           # run log files, retention, SSE streaming
  events/         # run and app events, dispatcher (masking, batching, buffering)
    sinks/        # one module per event sink: seq.py, ...
  db/             # SQLAlchemy models, engine and session
    migrations/   # Alembic environment and revisions (shipped in the package, run at startup)
  gitstore/       # auto-commit and history of the scripts folder (M2)
alembic.ini       # config for the alembic command (make migrate / make migration)
tests/unit/  tests/integration/  tests/e2e/
examples/scripts/
docs/
```

Keep modules aligned with the `area:` labels. A module must not import from `web/` (web depends on the core, never the other way round).

## Commands

```
make dev        # docker compose -f compose.dev.yaml up (app with reload + local Seq as an example event sink)
make check      # ruff check, ruff format --check, mypy, pytest (steps in tools/check.sh)
make test       # pytest only
make fmt        # ruff format + ruff check --fix
make check-docker / test-docker / fmt-docker / i18n-docker / i18n-compile-docker / i18n-add-docker   # the same inside a uv container; only Docker needed
make migrate    # alembic upgrade head on DATA_DIR (the app also migrates at startup)
make migration name="add runs table"   # alembic revision --autogenerate
make image      # build the production image as marten:local
make test-image # checks in the image test stage + smoke tests of the runtime image (what CI and the server run)
make schema     # export the script.yaml JSON Schema to docs/script-manifest.schema.json (schema-docker: in a container)
make i18n       # extract messages and update all .po catalogs
make i18n-compile   # compile .po catalogs to .mo
make i18n-add lang=de   # start a catalog for a new language
```

Run `make check` before declaring any task done. If it fails, fix it; do not hand over red work.

The maintainer's workstation is Windows without Python or uv: run checks with `make check-docker` (through WSL, which has make and Docker). pre-commit hooks are configured in `.pre-commit-config.yaml` but not installed locally; CI runs the same checks.

## Workflow for every issue

1. Read the issue in `docs/roadmap.md` (or on GitHub) and the relevant parts of `docs/spec.md`.
2. For anything bigger than a trivial change, present a short plan (files to touch, approach, open questions) and wait for the maintainer's OK.
3. Work on a branch named `<type>/<issue-number>-<short-slug>`, e.g. `feat/12-ssh-executor`.
4. One issue = one PR. Do not mix unrelated changes; note anything else you notice as a suggested follow-up issue.
5. Commits follow [Conventional Commits](https://www.conventionalcommits.org/): `feat(runner): stream SSH output as events`. Scopes match the `area:` labels. Add a DCO sign-off (`git commit -s`).
6. The PR description uses the template, links the issue with `Closes #N` and ticks the Definition of Done.
7. Summarise for the maintainer what changed, how it was tested and anything they should review closely.

## Definition of Done

- Code and tests are written; `make check` passes.
- Database changes come with an Alembic migration that upgrades and downgrades.
- Behaviour changes are reflected in `docs/` and example `script.yaml` files.
- New or changed UI strings are extracted and translated in every catalog (`make i18n`); no empty or fuzzy entries.
- The change was exercised in `compose.dev.yaml` (say how).
- Changes in `auth`, `runner`, `ssh` or secret handling are flagged for a separate security review.

## Code rules

- Full type hints; mypy strict must pass. `# type: ignore` only with an error code and a comment explaining why.
- Async for I/O. Never block the event loop (no `subprocess.run`, no sync file I/O on large files in request handlers).
- No module-level mutable state. Shared objects live on `app.state` or are injected via FastAPI dependencies.
- Configuration only through `config.Settings`; never read `os.environ` elsewhere.
- Use `logging` from the standard library for the app's own logs; script output goes through `logs/` and `events/`, never through the app logger. Core code emits events only through the dispatcher and never imports a specific sink.
- Small functions, explicit names, docstrings on public functions. No dead code, no commented-out code.
- Templates: server-rendered HTML with htmx attributes. Mobile-first layout. No inline JavaScript except tiny htmx glue.
- Never build app URLs by hand (templates, redirects, htmx attributes, SSE endpoints, cookies): use `url_for` or the helper that applies `BASE_PATH`.
- Keep integration points open (spec §11): hosts are looked up by name, the interpreter for a local script is chosen in one function, script secrets come through the provider interface, notifications go through Apprise, events through the dispatcher. Do not hard-code "the one host", "the one logger" or "the one notifier".
- Blocking third-party libraries (e.g. Apprise) run via their async API or `asyncio.to_thread`, never directly on the event loop.
- Every user-visible UI string goes through gettext (`{% trans %}` / `_()` in templates, `gettext` / `ngettext` in Python); no hard-coded UI text. Use `ngettext` for anything with a count. Dates, times and numbers in the UI are formatted with Babel for the active language. Events, app logs and API responses are not translated.

## Security rules (non-negotiable)

This application executes arbitrary code by design. Treat every change as security-relevant.

- Every route requires authentication except `/login`, `/health` and static assets. Webhooks use per-script tokens (M2); a future `/metrics` endpoint uses a token.
- Forwarded headers (`X-Forwarded-*`) and the proxy identity header are trusted only from `TRUSTED_PROXIES`. In `AUTH_MODE=proxy`, requests from any other peer get 403.
- The app process never runs as root; the image entrypoint only aligns `PUID`/`PGID` and drops privileges.
- Every state-changing request (POST/PUT/DELETE) is CSRF-protected.
- Never use `shell=True`. Local processes start with an argument list. Remote commands are built with `shlex.quote` for every parameter value.
- SSH host keys are pinned via `known_hosts`; an unknown or changed key aborts the connection.
- Secret values never appear in log files, events, HTML, exceptions or test snapshots. Masking is applied before anything is written.
- File paths coming from users (editor, output downloads) are resolved and checked to stay inside the allowed root (no path traversal, no symlink escapes).
- Never commit credentials, keys or real hostnames. Tests use fixtures and generated keys.
- Passwords: argon2 hashes only. Login attempts are rate-limited.

## Database

- All schema changes via Alembic migrations in `src/marten/db/migrations/versions/`; the app upgrades the database at startup. Never edit a migration that has been merged; add a new one.
- Store timestamps in UTC; convert to the configured timezone only for display and cron evaluation.
- No SQLite-specific SQL outside `db/`; keep migrations portable so PostgreSQL stays possible (spec §11).

## Tests

- Unit tests for pure logic (manifest validation, cron calculation, masking, quoting).
- Integration tests for runners: real subprocesses for the local runner; a disposable SSH server container for the SSH runner.
- Test the unhappy paths: timeouts, non-zero exit codes, killed processes, event sink unavailable, invalid manifests.
- Coverage target: 80% for `runner`, `scheduler`, `auth`, `manifest`, `events`.

## Things not to do

- Do not add features outside the current issue, even small ones.
- Do not add multi-user support, roles, distributed workers or DAG dependencies (explicit non-goals).
- Do not change the license, the public `script.yaml` format or the event names and properties without an ADR.
- Do not push to `main`, force-push shared branches, create releases or tags unless the issue says so.
