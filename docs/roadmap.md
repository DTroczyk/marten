# Roadmap

Milestones and issues for v0.1–v1.0. Each `###` entry becomes a GitHub issue (see `tools/bootstrap_github.py`). Estimates are maintainer hours, including review.

Format of an entry (keep it, the bootstrap script parses it):

```
### <ID> <conventional-commit-style title>
Labels: <label>, <label>
Estimate: <hours>h

<description>

**Acceptance criteria**
- [ ] ...
```

## M0 – Project setup

An empty but complete repository: `docker compose up` starts a skeleton with `/health`, and CI checks every PR.

### M0-01 chore: initialize repository with uv, src layout and license
Labels: type: chore, area: infra, priority: p1
Estimate: 1h

Create the Python project with uv using the `src/marten/` layout. Add the AGPL-3.0 license, `.gitignore`, `.editorconfig` and an empty package.

**Acceptance criteria**
- [ ] `uv sync` creates the environment from `pyproject.toml` and `uv.lock`.
- [ ] `LICENSE` contains AGPL-3.0; `pyproject.toml` declares `AGPL-3.0-only`.
- [ ] Python requirement is `>=3.12`.

### M0-02 chore: add ruff, mypy, pytest and pre-commit
Labels: type: chore, area: infra, priority: p1
Estimate: 2h

Configure tooling in `pyproject.toml` and add a `Makefile` with the targets listed in `CLAUDE.md`.

**Acceptance criteria**
- [ ] ruff enabled with at least `E, F, I, B, UP, S, SIM, RUF` rule sets and the formatter.
- [ ] mypy runs in strict mode on `src/`.
- [ ] pytest with pytest-asyncio and coverage; one placeholder test passes.
- [ ] pre-commit runs ruff, mypy, gitleaks and shellcheck.
- [ ] `make check` runs everything and fails on any error.

### M0-03 ci: add workflow for lint, type check and tests
Labels: type: chore, area: infra, priority: p1
Estimate: 2h

GitHub Actions workflow running on pull requests and pushes to `main`.

**Acceptance criteria**
- [ ] Jobs: ruff, mypy, pytest with coverage report.
- [ ] uv cache is used; a typical run takes under 3 minutes.
- [ ] The workflow is a required status check for `main`.

### M0-04 build: add multi-stage Dockerfile and compose files
Labels: type: chore, area: infra, priority: p1
Estimate: 3h

Production image and two compose files: `compose.yaml` (production example) and `compose.dev.yaml` (reload, source mounted, local Seq container as an example event sink).

**Acceptance criteria**
- [ ] The app process never runs as root; the image contains `uv`.
- [ ] Entrypoint aligns the app user with `PUID`/`PGID` (default 1000), fixes ownership of `/data`, then drops privileges (`setpriv`); with an explicit non-root `user:` it skips this step. Both paths tested.
- [ ] A `test` stage runs `tools/check.sh`, so CI and the maintainer's server test from the same image.
- [ ] `HEALTHCHECK` calls `/health`.
- [ ] Volumes for `/scripts`, `/config`, `/data` are declared and documented.
- [ ] `make dev` starts the app and Seq with `EVENT_SINKS=seq`; Seq UI reachable on localhost.
- [ ] CI builds the image on every PR (no push yet).

### M0-05 feat(core): app skeleton with settings and health endpoint
Labels: type: feature, area: infra, priority: p1
Estimate: 3h

FastAPI app factory, `config.Settings` with the variables from spec §6, standard logging setup, `/health` endpoint.

**Acceptance criteria**
- [ ] `GET /health` returns `200 {"status": "ok", "version": "<version>"}`.
- [ ] Missing required settings produce a clear startup error naming the variable; requirements depend on `AUTH_MODE` and `EVENT_SINKS`.
- [ ] Secret settings accept `<NAME>_FILE`; setting both forms is an error; secrets never appear in `repr` or logs.
- [ ] `BASE_PATH` is applied as the app's root path; `/health` works under it.
- [ ] `TRUSTED_PROXIES` parsed as IPs/CIDRs.
- [ ] Settings are covered by unit tests.

### M0-06 docs: add README skeleton and community files
Labels: type: docs, priority: p2
Estimate: 1.5h

**Acceptance criteria**
- [ ] README: one-paragraph pitch, status ("pre-release"), security warning (LAN/VPN only), AI-assistance disclosure, license.
- [ ] CONTRIBUTING.md: issue-first policy, maintainer decides scope, DCO sign-off, no external PRs accepted before v1.0.
- [ ] SECURITY.md: private reporting via GitHub security advisories.
- [ ] CODE_OF_CONDUCT.md (Contributor Covenant).

### M0-07 docs: add initial ADRs
Labels: type: docs, priority: p2
Estimate: 1.5h

Record the decisions already made, based on `docs/spec.md`.

**Acceptance criteria**
- [ ] `docs/adr/0001-record-architecture-decisions.md`
- [ ] `0002-python-fastapi-htmx-stack.md`
- [ ] `0003-sqlite-for-state-files-for-definitions.md`
- [ ] `0004-run-host-scripts-over-ssh.md`
- [ ] `0005-agpl-license-and-dco.md`

### M0-08 chore: configure labels, milestones, templates and branch protection
Labels: type: chore, area: infra, priority: p2
Estimate: 1h

Most of this is done by `tools/bootstrap_github.py`; this issue covers templates and settings.

**Acceptance criteria**
- [ ] Issue forms: bug report, feature request.
- [ ] PR template containing the Definition of Done checklist from `CLAUDE.md`.
- [ ] `main` protected: PR required, CI required, linear history, no force push.

### M0-09 docs: add CLAUDE.md, spec and roadmap
Labels: type: docs, priority: p1
Estimate: 0.5h

Commit the prepared `CLAUDE.md`, `docs/spec.md`, `docs/roadmap.md` and `tools/bootstrap_github.py`.

**Acceptance criteria**
- [ ] Files are in the repository and referenced from README ("Development").

### M0-10 ci: add CodeQL, gitleaks and Renovate
Labels: type: security, area: infra, priority: p2
Estimate: 1h

**Acceptance criteria**
- [ ] CodeQL workflow for Python runs on PRs and weekly.
- [ ] gitleaks runs in CI.
- [ ] Renovate configured with weekly grouped updates and lock file maintenance.

## M1 – MVP (v0.1.0)

Done when the nightly onsite backup runs from the panel over SSH, the recipes script runs locally with links as a parameter, and both runs are visible in Seq from start to finish.

### M1-01 feat(db): add models and Alembic baseline
Labels: type: feature, area: infra, priority: p1
Estimate: 3h

Async SQLAlchemy setup with aiosqlite and the first migration.

**Acceptance criteria**
- [ ] Tables: `runs` (id, script_id, trigger, target, status, params JSON, started_at, finished_at, exit_code, duration_ms), `scheduled_runs` (one-time runs), `login_attempts`.
- [ ] Run statuses: `queued`, `running`, `succeeded`, `failed`, `timed_out`, `skipped`, `interrupted`.
- [ ] Migrations run automatically at startup and via `make migrate`; downgrade works.
- [ ] SQLite runs in WAL mode.

### M1-02 feat(manifest): load and validate script.yaml
Labels: type: feature, area: manifest, priority: p1
Estimate: 4h

Pydantic model of the manifest per spec §4, discovery of script folders, JSON Schema export.

**Acceptance criteria**
- [ ] Every folder in `SCRIPTS_DIR` with a `script.yaml` is discovered; the folder name is the script id.
- [ ] Invalid manifests are reported with field-level errors and never crash the app.
- [ ] Durations (`30s`, `15m`, `2h`) and cron expressions are validated.
- [ ] Manifests are reloaded when files change (polling is fine).
- [ ] JSON Schema is exported to `docs/script-manifest.schema.json` by a make target.
- [ ] Unit tests cover valid examples from the spec and every validation rule.
- [ ] `run.target` accepts `local` or a configured host name (`host` in v0.1); unknown targets and unknown fields are validation errors.

### M1-03 feat(auth): single-user login with sessions and CSRF
Labels: type: feature, area: auth, priority: p1, type: security
Estimate: 5h

**Acceptance criteria**
- [ ] Login page; password verified against `APP_PASSWORD_HASH` (argon2).
- [ ] CLI command `python -m marten hash-password` prints a hash.
- [ ] Session cookie: signed, `HttpOnly`, `SameSite=Strict`, `Secure` configurable, `Path` = `BASE_PATH`, expires after `SESSION_MAX_AGE`.
- [ ] CSRF token validated on every POST/PUT/DELETE; htmx requests send it via header.
- [ ] 5 failed attempts per 15 minutes per client IP → 429; `LoginFailed` event logged. Client IP honours `X-Forwarded-For` only from `TRUSTED_PROXIES` (tested both ways).
- [ ] Authentication is a dependency with one implementation per `AUTH_MODE`, so proxy mode (M2-09) plugs in without touching routes.
- [ ] All routes except `/login`, `/health` and static assets redirect to login when unauthenticated (tested).
- [ ] Login page and its error messages available in English and Polish (after M1-16).

### M1-16 feat(web): i18n infrastructure with English and Polish
Labels: type: feature, area: web, priority: p1
Estimate: 4h

Implements spec §10. Comes before M1-04 so every page is built translatable from the start; numbered M1-16 because it was added after the roadmap was published.

**Acceptance criteria**
- [ ] Babel added as a dependency; Jinja2 i18n extension enabled; `gettext` / `ngettext` available in templates and Python.
- [ ] Catalogs in `src/marten/locales/<lang>/LC_MESSAGES/messages.po` for `en` and `pl`; supported languages derived from the catalogs present.
- [ ] Language resolved per request: `marten_lang` cookie → `Accept-Language` → `DEFAULT_LANGUAGE`; unsupported values ignored (unit-tested).
- [ ] Language switcher on every page including login: POST, CSRF-protected, sets the cookie, redirects back to a same-origin path only.
- [ ] Helpers for formatting dates, times, durations and numbers in the active language and the configured timezone; Polish plural forms tested.
- [ ] `<html lang>` matches the active language.
- [ ] Make targets `i18n`, `i18n-compile`, `i18n-add`; `.mo` files compiled in the image build and before tests, not committed.
- [ ] `make check` fails when a catalog has untranslated or fuzzy entries.
- [ ] `docs/translating.md` explains how to add a language.

### M1-04 feat(web): responsive layout, script list and detail
Labels: type: feature, area: web, priority: p1
Estimate: 5h

**Acceptance criteria**
- [ ] Base layout usable at 380 px width; navigation: Scripts, Runs, Logout.
- [ ] Script list: name, description, target, last run status and time, next scheduled run, invalid-manifest badge.
- [ ] Script detail: description, schedule, recent runs.
- [ ] Pages render without JavaScript errors; htmx used for partial updates.
- [ ] All UI text available in English and Polish; dates and times formatted for the active language.
- [ ] Every link, form action, redirect, htmx and static URL works with `BASE_PATH` set (tested with `/marten`).

### M1-05 feat(web): generate run form from manifest params
Labels: type: feature, area: web, priority: p1
Estimate: 3h

**Acceptance criteria**
- [ ] Inputs for `text`, `textarea`, `number`, `checkbox`, `select` with labels, help text and defaults.
- [ ] Server-side validation of required fields and types; errors shown next to fields.
- [ ] Submitting starts a run and redirects to the run detail page.
- [ ] Form chrome and validation messages available in English and Polish; manifest labels and help shown as written.

### M1-06 feat(runner): local executor with timeout and kill
Labels: type: feature, area: runner, priority: p1
Estimate: 5h

**Acceptance criteria**
- [ ] `.py` commands run via `uv run`, `.sh` via `bash`, chosen in one function (extension → argv) so `run.interpreter` can be added later; working directory is the script folder; no `shell=True`.
- [ ] Environment per spec §4 (`PARAM_*`, `RUN_*`, listed secrets only); the app's own environment is not leaked except a safe allowlist (`PATH`, `HOME`, `TZ`, `LANG`, uv cache).
- [ ] stdout and stderr are streamed line by line to subscribers.
- [ ] Timeout kills the whole process group (SIGTERM, then SIGKILL after 10 s) and marks the run `timed_out`.
- [ ] Runs left `running` after a restart are marked `interrupted` at startup.
- [ ] Integration tests: success, non-zero exit, timeout, large output.

### M1-07 feat(runner): SSH executor with pinned host key
Labels: type: feature, area: ssh, area: runner, priority: p1
Estimate: 5h

**Acceptance criteria**
- [ ] Connects with asyncssh using `SSH_*` settings; key from `SSH_KEY_PATH`.
- [ ] The `SSH_*` settings define a host named `host`; the executor looks hosts up by name, so more named hosts can be added later (M4-03).
- [ ] Host key verified against `SSH_KNOWN_HOSTS_PATH`; unknown or changed key fails the run with a clear message.
- [ ] Parameters and `RUN_*` values prepended as `KEY=<shlex.quote(value)>`; a test proves quoting with spaces, quotes, `$()` and newlines.
- [ ] Output streamed line by line; exit code captured.
- [ ] Timeout closes the channel and sends a signal to the remote process; run marked `timed_out`.
- [ ] Integration test against a disposable SSH server container.

### M1-08 feat(runner): concurrency policy skip and queue
Labels: type: feature, area: runner, priority: p2
Estimate: 2h

**Acceptance criteria**
- [ ] `skip`: a second run of a running script is recorded as `skipped` and emits `RunSkipped`.
- [ ] `queue`: the second run waits and starts when the first ends.
- [ ] Different scripts run in parallel.

### M1-09 feat(logs): run log files, live SSE view and retention
Labels: type: feature, area: runner, area: web, priority: p1
Estimate: 5h

**Acceptance criteria**
- [ ] Each run writes `/data/runs/<script>/<run>/log.txt` with timestamps and stream marker (out/err).
- [ ] Run detail page shows the log live via SSE and the full log after completion.
- [ ] Logs larger than 5 MB keep the last 5 MB with a truncation marker.
- [ ] After each run, runs beyond `keep_runs` are deleted (row, log, outputs).
- [ ] Secret values are masked before writing (unit-tested).

### M1-10 feat(events): event dispatcher with pluggable sinks and Seq sink
Labels: type: feature, area: events, priority: p1
Estimate: 6h

Implements spec §5 and ADR 0007.

**Acceptance criteria**
- [ ] All event types from spec §5 with the listed levels, templates and common properties, as sink-independent objects.
- [ ] Sink interface and registry; `EVENT_SINKS` selects sinks; unknown names or missing sink settings stop startup with a clear error.
- [ ] Dispatcher: masking before events are built, batches every 1–2 s, per-sink bounded buffer with dropped-event counter, retries; a failing sink never fails a run or delays other sinks.
- [ ] With `EVENT_SINKS` empty, no events leave the app and nothing else changes.
- [ ] `seq` sink: CLEF via `POST {SEQ_URL}/api/events/raw?clef`, `X-Seq-ApiKey` when set.
- [ ] Tests: dispatcher with a fake sink (batching, buffering, drops, failure isolation); Seq sink against a fake HTTP server (payload format, retry, Seq unavailable).
- [ ] `docs/event-sinks.md`: available sinks and how to add a new one.

### M1-11 feat(scheduler): cron and one-time runs
Labels: type: feature, area: scheduler, priority: p1
Estimate: 5h

**Acceptance criteria**
- [ ] Cron from manifests evaluated in `TZ`, including DST changes (tested for Europe/Warsaw).
- [ ] One-time runs can be created from the script detail page (date, time, parameters) and cancelled.
- [ ] Missed runs during downtime are not caught up; overdue one-time runs are marked `skipped` with a reason.
- [ ] Manifest changes update schedules without restart.
- [ ] Next run time shown in the UI.

### M1-12 feat(web): run history and run detail
Labels: type: feature, area: web, priority: p2
Estimate: 3h

**Acceptance criteria**
- [ ] Runs page: all runs, newest first, filter by script and status.
- [ ] Run detail: trigger, target, parameters (secrets masked), start, duration, exit code, status, log.
- [ ] "Run again with the same parameters" button.
- [ ] Statuses, triggers, filters and durations available in English and Polish.

### M1-13 test: integration tests for runners and scheduler
Labels: type: chore, area: runner, area: scheduler, priority: p2
Estimate: 5h

**Acceptance criteria**
- [ ] End-to-end path without a browser: trigger → run → log file → fake event sink → retention.
- [ ] Coverage ≥ 80% for `runner`, `scheduler`, `auth`, `manifest`, `events`.
- [ ] Tests run in CI including the SSH server container.

### M1-14 docs: installation and script manifest guide
Labels: type: docs, priority: p2
Estimate: 2h

**Acceptance criteria**
- [ ] README: installation with compose, generating the password hash, mounting volumes.
- [ ] `docs/host-ssh-setup.md`: host user, key, `authorized_keys` options, `sudoers` example, `known_hosts`.
- [ ] `docs/script-manifest.md`: every field with examples.

### M1-15 chore(release): v0.1.0
Labels: type: chore, area: infra, priority: p2
Estimate: 1h

**Acceptance criteria**
- [ ] Tag `v0.1.0`, CHANGELOG entry, image `0.1.0` published to GHCR.
- [ ] Maintainer's onsite backup and recipes script run successfully from the release image.

### M1-17 ci(infra): publish the container image to GHCR
Labels: type: chore, area: infra, priority: p1
Estimate: 2h

Image distribution per ADR 0009. Must be merged before M1-15, so that tagging `v0.1.0` publishes the first image for the maintainer's server.

**Acceptance criteria**
- [ ] Version tags publish to `ghcr.io/dtroczyk/marten` after the test stage and the smoke tests pass; pushes to `main` publish nothing.
- [ ] Pre-release tags (`vX.Y.Z-beta.N`) publish their exact version and `beta`; stable tags publish `X.Y.Z`, `X.Y` (plus `X` from 1.0) and `latest`.
- [ ] Images carry OCI labels, provenance and an SBOM attestation; only the publish job has `packages: write`.
- [ ] README shows how to pull the image (including `docker login` while the package is private); the package is linked to the repository. Making it public is optional (ADR 0009).

## M2 – Daily driver (v0.2.0)

Done when the host's cron is disabled and the panel has run for 2–4 weeks without surprises.

### M2-01 feat(editor): create scripts from template and edit files
Labels: type: feature, area: web, priority: p1
Estimate: 8h

**Acceptance criteria**
- [ ] "New script" creates a folder from a template (local Python, local shell, host command).
- [ ] File tree per script: open, edit, create, rename, delete files; CodeMirror with syntax highlighting.
- [ ] `script.yaml` validated live against the JSON Schema.
- [ ] All paths are confined to the script folder (path traversal and symlink tests).
- [ ] Usable on a phone for small edits.

### M2-02 feat(gitstore): auto-commit on save with per-script history
Labels: type: feature, area: manifest, priority: p1
Estimate: 6h

**Acceptance criteria**
- [ ] `/scripts` initialised as a Git repository if it is not one.
- [ ] Every save creates a commit `Update <script>/<file> via web editor`.
- [ ] History per script folder with diff view; restoring a previous version creates a new commit.
- [ ] Optional push to a configured remote; failures shown, never blocking saves.

### M2-03 feat(lint): run shellcheck and ruff on save
Labels: type: feature, area: web, priority: p3
Estimate: 3h

**Acceptance criteria**
- [ ] `.sh` files checked with shellcheck, `.py` with ruff after save.
- [ ] Findings shown next to the file with line numbers; they never block saving or running.

### M2-04 feat(outputs): view, copy and download run outputs
Labels: type: feature, area: web, priority: p1
Estimate: 3h

**Acceptance criteria**
- [ ] Files in `RUN_OUTPUT_DIR` listed on the run detail page.
- [ ] Markdown and text previewed with a "Copy" button; any file downloadable.
- [ ] Outputs deleted together with the run by retention.

### M2-05 feat(api): token-authenticated webhook to trigger runs
Labels: type: feature, area: web, type: security, priority: p2
Estimate: 3h

**Acceptance criteria**
- [ ] `POST /api/scripts/<id>/runs` with a per-script token (generated in the UI, stored hashed).
- [ ] JSON body with parameters, validated like the form.
- [ ] Response contains the run id; trigger recorded as `webhook`.
- [ ] Rate-limited; tokens can be revoked.

### M2-06 feat(secrets): per-script secrets with log masking
Labels: type: feature, area: runner, type: security, priority: p1
Estimate: 3h

The provider interface, reading `secrets.env` per run, injecting listed secrets and masking output lines and events ship with M1-06; this issue completes the rest.

**Acceptance criteria**
- [ ] `secrets.env` parsed at startup and on change.
- [ ] Secrets reach the runner through a small provider interface; `secrets.env` is its first implementation (other providers: M4-07).
- [ ] Only secrets listed in the manifest are injected.
- [ ] Masking applied to log files, SSE, events and the run detail page (tests for each).
- [ ] Missing secret → run fails before start with a clear message.

### M2-07 feat(notify): notifications via Apprise on failure
Labels: type: feature, area: runner, priority: p2
Estimate: 3h

Implements spec §11 "Notifications". New dependency: `apprise`.

**Acceptance criteria**
- [ ] With `NOTIFY_URLS` set, failed and timed-out runs send a notification to every URL with script name, status and duration, plus a link to the run when `PUBLIC_URL` is set.
- [ ] Per-script opt-out in the manifest (`notify: false`).
- [ ] Delivery is non-blocking (Apprise async API or `asyncio.to_thread`); failures go to the app log and never fail a run.
- [ ] `NOTIFY_URLS` is a secret: supports `NOTIFY_URLS_FILE`, never logged or shown.
- [ ] Tested with a fake notifier; checked manually against a Discord webhook; `docs/notifications.md` shows Discord as the example.

### M2-09 feat(auth): reverse proxy authentication
Labels: type: feature, area: auth, type: security, priority: p2
Estimate: 4h

Implements `AUTH_MODE=proxy` from spec §7 for setups behind Authelia, Authentik, oauth2-proxy and similar.

**Acceptance criteria**
- [ ] With `AUTH_MODE=proxy`, a request is authenticated when its direct peer is in `TRUSTED_PROXIES` and `AUTH_PROXY_HEADER` (default `Remote-User`) is non-empty; any other request gets 403.
- [ ] Startup fails when `TRUSTED_PROXIES` is empty in proxy mode; `APP_PASSWORD_HASH` is not required.
- [ ] The login page is disabled; Logout points to `AUTH_PROXY_LOGOUT_URL` or is hidden.
- [ ] CSRF protection unchanged.
- [ ] Tests: trusted peer with and without header, untrusted peer with a spoofed header.
- [ ] `docs/reverse-proxy.md`: subpath (`BASE_PATH`), forwarded headers and proxy auth examples for Authelia and Authentik.

### M2-08 chore(release): v0.2.0
Labels: type: chore, area: infra, priority: p2
Estimate: 1h

**Acceptance criteria**
- [ ] Tag `v0.2.0`, CHANGELOG entry, image pushed.

## M3 – Public release (v1.0.0)

Done when a stranger installs the app from the README in 10 minutes and the security review has no open findings.

### M3-01 test: add Playwright end-to-end tests
Labels: type: chore, area: web, priority: p2
Estimate: 6h

**Acceptance criteria**
- [ ] Scenarios: login/logout, run with parameters, live log, run history, editor save.
- [ ] Desktop and mobile viewport.
- [ ] Language switch scenario; key pages checked in English and Polish.
- [ ] Main scenarios also pass with `BASE_PATH=/marten` behind a reverse proxy.
- [ ] Run in CI against the built image.

### M3-02 security: hardening review before 1.0
Labels: type: security, priority: p1
Estimate: 6h

**Acceptance criteria**
- [ ] Security headers (CSP without `unsafe-inline` scripts, `X-Frame-Options`, `Referrer-Policy`).
- [ ] Review of auth (both modes), forwarded-header trust, CSRF, path handling, SSH quoting, secret masking, webhook tokens and the image entrypoint by a fresh review session and a second person.
- [ ] `docs/security-model.md` written; findings fixed or documented.

### M3-03 ci: publish multi-arch image with signature and SBOM
Labels: type: chore, area: infra, type: security, priority: p1
Estimate: 4h

**Acceptance criteria**
- [ ] buildx images for amd64 and arm64 on tags, pushed to GHCR.
- [ ] Images signed with cosign (keyless); SBOM generated with syft and attached.
- [ ] Trivy scan fails the release on critical vulnerabilities.

### M3-04 ci: automate releases with release-please
Labels: type: chore, area: infra, priority: p2
Estimate: 2h

**Acceptance criteria**
- [ ] release-please opens release PRs from Conventional Commits and maintains CHANGELOG.md.
- [ ] Merging the release PR creates the tag and triggers the image build.

### M3-05 docs: documentation site with screenshots
Labels: type: docs, priority: p1
Estimate: 8h

**Acceptance criteria**
- [ ] MkDocs Material site on GitHub Pages: install, configuration, reverse proxy, host SSH setup, manifest reference, event sinks, notifications, translating, upgrade, FAQ.
- [ ] Screenshots and a short GIF from a phone.
- [ ] Honest comparison page with Dagu, Semaphore UI and script-server.

### M3-06 feat(examples): example scripts
Labels: type: feature, area: manifest, priority: p2
Estimate: 4h

**Acceptance criteria**
- [ ] `examples/scripts/`: host backup over SSH, disk check, recipe converter using Ollama with prompts in files.
- [ ] Each example has a README and runs as-is after setting secrets.

### M3-07 docs: upgrade, backup and support policy
Labels: type: docs, priority: p2
Estimate: 2h

**Acceptance criteria**
- [ ] How to upgrade between versions; migrations are automatic.
- [ ] What to back up (`/data`, `/config`, `/scripts`).
- [ ] Which versions are supported with security fixes.

### M3-08 chore: Unraid template and quick start
Labels: type: chore, area: infra, priority: p3
Estimate: 2h

**Acceptance criteria**
- [ ] Unraid Community Apps template in the repo, with `PUID`/`PGID`.
- [ ] Quick start: a single compose file and three commands.

### M3-09 chore(release): v1.0.0 and announcement
Labels: type: chore, priority: p1
Estimate: 3h

**Acceptance criteria**
- [ ] `FUNDING.yml` added, release `v1.0.0` published on GHCR and Docker Hub.
- [ ] Announcement posts prepared (r/selfhosted, selfh.st submission).

### M3-10 ci(infra): publish stable releases to Docker Hub
Labels: type: chore, area: infra, priority: p2
Estimate: 2h

Image distribution per ADR 0009: from 1.0, stable releases are also available on Docker Hub.

**Acceptance criteria**
- [ ] Non-pre-release tags from `v1.0.0` on are also pushed to Docker Hub as `X.Y.Z`, `X.Y`, `X` and `latest`; pre-releases and `beta` stay on GHCR only.
- [ ] The Docker Hub image has the same digest, signature and SBOM as on GHCR (copied, not rebuilt).
- [ ] Docker Hub credentials are repository secrets (access token, not password); the Docker Hub description is synced from the README.

## M4 – Backlog (after v1.0)

Planned integration points from spec §11. Not scheduled; picked up when there is demand. The constraints in spec §11 keep each of them a small, additive change.

### M4-01 feat(events): OTLP event sink
Labels: type: feature, area: events, priority: p3
Estimate: 4h

**Acceptance criteria**
- [ ] `otlp` sink sends events as OpenTelemetry logs over OTLP/HTTP to a configured endpoint (`OTLP_*` settings).
- [ ] Event properties mapped to log attributes; tested against an OpenTelemetry Collector container.
- [ ] `docs/event-sinks.md` shows Loki and Elastic through a collector.

### M4-02 feat(events): JSON lines stdout event sink
Labels: type: feature, area: events, priority: p3
Estimate: 2h

**Acceptance criteria**
- [ ] `json-stdout` sink writes one JSON object per event to stdout, for Docker log drivers and log shippers.
- [ ] Format documented and stable.

### M4-03 feat(ssh): multiple named SSH hosts
Labels: type: feature, area: ssh, area: runner, priority: p3
Estimate: 4h

**Acceptance criteria**
- [ ] Hosts defined in `/config/hosts.yaml` (name, address, port, user, key, known_hosts); `SSH_*` still defines `host`.
- [ ] `run.target` accepts every configured name; the script list shows the target.
- [ ] Host keys pinned per host.

### M4-04 feat(runner): custom interpreters via run.interpreter
Labels: type: feature, area: runner, area: manifest, priority: p3
Estimate: 3h

**Acceptance criteria**
- [ ] Optional `run.interpreter` (argv list, e.g. `["node"]`) overrides the extension-based choice for local scripts.
- [ ] Missing interpreter fails the run before start with a clear message.
- [ ] Docs: extending the image with extra runtimes (`FROM` + package install).

### M4-05 feat(api): Prometheus metrics endpoint
Labels: type: feature, area: web, priority: p3
Estimate: 3h

**Acceptance criteria**
- [ ] `/metrics` in Prometheus text format: runs by script and status, durations, last run timestamp, dropped events per sink.
- [ ] Protected by a bearer token (`METRICS_TOKEN`, supports `_FILE`); disabled when unset.
- [ ] Dependency choice (client library or hand-written exposition) agreed with the maintainer.

### M4-06 feat(api): MQTT and Home Assistant integration
Labels: type: feature, area: web, priority: p3
Estimate: 6h

**Acceptance criteria**
- [ ] Publishes run state changes to MQTT; Home Assistant discovery for per-script sensors and run buttons.
- [ ] Triggering a run via MQTT validates parameters like the form.
- [ ] Disabled unless `MQTT_*` settings are present.

### M4-07 feat(secrets): additional secret providers
Labels: type: feature, area: runner, type: security, priority: p3
Estimate: 4h per provider

**Acceptance criteria**
- [ ] Providers behind the interface from M2-06: Docker secrets directory first, then Vault, Infisical or Bitwarden on demand.
- [ ] Secrets fetched per run, masked like `secrets.env` values, never cached on disk.

### M4-08 feat(db): PostgreSQL support
Labels: type: feature, area: infra, priority: p3
Estimate: 4h

**Acceptance criteria**
- [ ] `DATABASE_URL` selects PostgreSQL; SQLite stays the default.
- [ ] Migrations and integration tests run against both databases in CI.
