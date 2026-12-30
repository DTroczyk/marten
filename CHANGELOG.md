# Changelog

All notable changes to Marten are documented in this file. The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0, minor versions may contain breaking changes; they are called out here.

## [Unreleased]

### Changed

- The recipes example now writes the recipes in the maintainer's format, the same Markdown that Google Docs exports: in Polish, a numbered heading, the ingredients as a table (name, household measure, grams) and the preparation as plain paragraphs. Ollama normalises every recipe; when it cannot, a recipe from schema.org data is kept as on the page with a note. A new `first_number` parameter sets the number of the first heading, and the list of sources ends the file ([#137](https://github.com/DTroczyk/marten/issues/137)).

## [0.3.0] - 2026-12-30

Stop running and queued runs from the panel, and a recipes example that fetches recipes.

When upgrading, note:

- The database is migrated at startup to add the run status `stopped`; on SQLite this rebuilds the `runs` table. Back up `/data` (stop the container and copy the folder) before upgrading. A downgrade turns stopped runs into `interrupted`.
- Event consumers (Seq queries, dashboards, alerts) see the new event `RunStopped` (Warning) when you stop a run ([#127](https://github.com/DTroczyk/marten/issues/127)).

### Added

- A "Stop" button on the run page and next to running and queued runs on the script page stops a run, or takes a queued run out of the queue, after a confirmation; the page shows "Stopping…" until the run has ended. The process group is ended as on timeout, the run log says `marten: stopped from the panel`, and the run gets the new final status `stopped` and the new event `RunStopped` (Warning), not `RunFailed` or `RunTimedOut`. A database migration adds the status; downgrading turns stopped runs into `interrupted` ([#127](https://github.com/DTroczyk/marten/issues/127)).

### Changed

- The recipes example now fetches the recipes behind its links, one after another: it reads the page's schema.org recipe data first and asks Ollama (URL from the `OLLAMA_URL` secret, model chosen in the new `model` parameter) only for pages without it. It writes them to `recipes.md` (instead of `links.md`) in a plain interim layout; the final format is still to be decided. A link that fails leaves a short note and the others continue; the run fails only when no recipe was produced ([#137](https://github.com/DTroczyk/marten/issues/137)).

## [0.2.0] - 2026-12-30

Output files with preview and "Copy" on the run page, the running version in the footer, security headers and a batch of fixes. Upgrading is recommended.

When upgrading, note:

- If your reverse proxy sets its own `X-Frame-Options` or `Content-Security-Policy`, keep framing forbidden: Marten now sends `X-Frame-Options: DENY` and `frame-ancestors 'none'` itself ([#157](https://github.com/DTroczyk/marten/issues/157)).
- A container started with an explicit non-root `user:` now refuses to start with a clear error when that user cannot write to `/data` or the database files, instead of crashing later ([#117](https://github.com/DTroczyk/marten/issues/117)).

### Security

- Every response now forbids showing the panel in a frame on another page (`X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`), so a page cannot trick you into clicking "Run now" or another button through an invisible frame ([#157](https://github.com/DTroczyk/marten/issues/157)).
- Pages for a signed-in user are sent with `Cache-Control: no-store`, so the browser does not keep them (with your data and the form security token) after you sign out, e.g. to show them again with the back button ([#156](https://github.com/DTroczyk/marten/issues/156)).

### Added

- The run page lists the output files a local run wrote to `RUN_OUTPUT_DIR`, with size and time. Text files (`.md`, `.txt`, `.json`, `.csv`, ... up to 1 MiB) open in a preview with a "Copy" button that also works over plain HTTP; secrets are masked in the preview like in parameter values. Every file can be downloaded as it is. Symbolic links are never listed or served. The recipes example writes its links to `links.md` ([#29](https://github.com/DTroczyk/marten/issues/29)).
- The page footer shows the running version ("Marten 0.2.0") to signed-in users, so you can tell which image the server runs; the login page does not show it ([#148](https://github.com/DTroczyk/marten/issues/148)).

### Changed

- The README says that the image is built for `linux/amd64` only; on an arm64 server `docker pull` fails with "no matching manifest". Multi-arch images are planned in [#36](https://github.com/DTroczyk/marten/issues/36) ([#116](https://github.com/DTroczyk/marten/issues/116)).
- Each event sink's buffer is also capped at about 64 MiB of event text, not only at 10,000 events, so a sink that is down while scripts print long lines no longer holds gigabytes of memory; a batch being sent is capped at about 4 MiB too. Beyond either limit the oldest events are dropped and counted in the app log as before ([#118](https://github.com/DTroczyk/marten/issues/118)).

### Fixed

- A run whose start was cancelled just after it was recorded (e.g. the browser disconnected while you clicked "Run") stayed "running" or "queued" in the panel until the next restart. It is now marked "interrupted" at once and never executes ([#158](https://github.com/DTroczyk/marten/issues/158)).
- With `concurrency: queue`, a queued run whose row could not be recorded (e.g. the database stayed locked) let the next queued run start while the running one was still running. The next run now waits for the running one, so runs of one script never overlap ([#110](https://github.com/DTroczyk/marten/issues/110)).
- A form sent with an outdated security token (e.g. after signing in again in another tab) now shows a translated "Form expired" page with a link back to the page it came from, instead of raw JSON. The action is still not performed. htmx and API requests get the same 403 JSON answer as before ([#108](https://github.com/DTroczyk/marten/issues/108)).
- Started with an explicit non-root `user:` and a `/data` that user cannot write to, the app crashed at start with a database traceback ("unable to open database file"). It now checks `DATA_DIR` and the database files in it before it opens the database, and exits with a clear configuration error that names the path, its owner and the uid the app runs as ([#117](https://github.com/DTroczyk/marten/issues/117)).
- An `AppError` event for an error logged from a background thread (e.g. while a file is read or written off the main loop) was put into the event sink's buffer from that thread while the sink was being fed from the main loop, which could briefly miscount the buffer's size. Such events are now handed to the main loop before they are buffered ([#159](https://github.com/DTroczyk/marten/issues/159)).

## [0.1.2] - 2026-12-23

Security fixes, more fixes from the review of 0.1.0 and a polished UI. Upgrading is recommended.

When upgrading, note:

- Everyone is signed out once, because sessions are now bound to the password hash ([#109](https://github.com/DTroczyk/marten/issues/109)).
- The app log on stderr is now masked with the app's secret settings and the secrets of active runs ([#136](https://github.com/DTroczyk/marten/issues/136)).
- Behind a reverse proxy, pass the original `Host` header (nginx: `proxy_set_header Host $host;`) so that signing in after an expired session returns to the page you were on ([#107](https://github.com/DTroczyk/marten/issues/107)).
- Host commands run through `sudo`: read the new section of the host setup guide on stopping them and on the recommended wrapper ([#128](https://github.com/DTroczyk/marten/issues/128)).

### Security

- The login rate limit counts an IPv6 client by its /64 network, so rotating through addresses of one network no longer gives fresh attempts (IPv4 is unchanged; an IPv4-mapped IPv6 address counts as its IPv4 address). Logs and the `LoginFailed` event still show the full address. Login attempts that wait for their turn are capped at 4, at most one per client; a further attempt gets 429 with `Retry-After: 3` straight away instead of queueing without bound and delaying the owner's login. A client that is already rate-limited is answered before it queues, so it cannot fill the queue. A login request cancelled during the password check now keeps the check slot until the check ends, so two checks never run at once ([#105](https://github.com/DTroczyk/marten/issues/105)).
- Changing the password now signs out every session: the session cookie signature is bound to `APP_PASSWORD_HASH`, so a stolen cookie no longer stays valid for up to `SESSION_MAX_AGE` after a password change. Rotating `APP_SECRET_KEY` still signs out every session too; the README now says so. Upgrading to this version signs everyone out once ([#109](https://github.com/DTroczyk/marten/issues/109)).
- An error logged while a run was prepared or executed (e.g. an exception from the executor or from SSH) could quote that run's script secrets, and its `AppError` event sent them to the event sinks unmasked; the app log on stderr showed them too. `AppError` events and the app log are now masked with the script secrets of every queued or running run as well as the app's secret settings (the app log was not masked at all before). A script secret is still not masked in an error logged while no run of its script is active. While a run is active, each of its secrets of 4 or more characters is masked in every app log line and traceback, so a short value such as `prod` can also hide unrelated words in the app log; the app's own secret settings are now masked on stderr too ([#136](https://github.com/DTroczyk/marten/issues/136)).

### Added

- Cron schedules are described in words next to the expression on the script page and in the script list ("every day at 01:00", "on weekdays at 07:00", "every 15 minutes", ...). Expressions other than the common forms are shown as they are ([#129](https://github.com/DTroczyk/marten/issues/129)).
- The login form has a hidden username field (`autocomplete="username"`), so browsers and password managers can save the password without a warning ([#129](https://github.com/DTroczyk/marten/issues/129)).

### Changed

- Every page shows dates in one form: a medium date and the time without seconds (`24 gru 2026, 01:00`) ([#129](https://github.com/DTroczyk/marten/issues/129)).
- Run logs show each line's local time (`HH:MM:SS`) and text in columns, without the `out |` marker; standard error lines are highlighted, also in the live view. The log file format is unchanged; the live log stream now sends JSON lines ([#129](https://github.com/DTroczyk/marten/issues/129)).
- Run lists, the run filter and the run page show the script's name instead of its id (the run page also shows the id); runs are titled "Run #6" everywhere ([#129](https://github.com/DTroczyk/marten/issues/129)).
- Run statuses are badges with an icon and a colour per status and the status name, the same on every page ([#129](https://github.com/DTroczyk/marten/issues/129)).
- The script page groups "Start a run", "Schedule a one-time run", pending and skipped one-time runs and "Recent runs" into cards with one heading level; the date and time of a one-time run share a row on wide screens. Form buttons span the width only on phones ([#129](https://github.com/DTroczyk/marten/issues/129)).
- "Run again" is the run page's primary button and mentions parameters only when the run had some. "Sign out" in the header looks like a link, so the header fits one row on phones ([#129](https://github.com/DTroczyk/marten/issues/129)).

### Fixed

- The run filters no longer render the "Filter" button as a tall pill: the selects and the button share one row on wide screens and stack on phones ([#129](https://github.com/DTroczyk/marten/issues/129)).
- Run tables no longer scroll sideways: pages are wider on desktop, and below 600 px every run is shown as a card with its status first ([#129](https://github.com/DTroczyk/marten/issues/129)).
- The app has a favicon and an `apple-touch-icon`; `/favicon.ico` no longer answers 404 ([#129](https://github.com/DTroczyk/marten/issues/129)).
- The app log no longer prints a line for every request to Seq: `httpx` and `httpcore` log at WARNING only. With `EVENT_SINKS=seq` they logged about one line per second at INFO while scripts produced output, and a user name and password written in `SEQ_URL` would have been printed ([#112](https://github.com/DTroczyk/marten/issues/112)).
- Submitting a form (Run now, Cancel, Sign out) after the session expired, or after signing out in another tab, showed a blank page. It now leads to the login page, which returns to the form's page after signing in; that page is taken from the `Referer` header only when it comes from Marten's own address ([#107](https://github.com/DTroczyk/marten/issues/107)).
- A run that ends on an unexpected error in Marten itself (e.g. its output folder cannot be created) is no longer left with an empty log and no end event: its log gets the line `marten: internal error`, it records exit code 127 like a run that cannot start, and `RunFailed` is emitted; the error itself goes only to the app log (and its `AppError` event). Recording a run's result is retried once if the database fails, so the real result is kept. Parameter values and `script.yaml` defaults and options with lone surrogates (e.g. `"\ud800"`) are rejected instead of failing the run ([#111](https://github.com/DTroczyk/marten/issues/111)).
- Starting the app, `hash-password` and the container healthcheck no longer print `CryptographyDeprecationWarning: DSA is deprecated`. The warning comes from asyncssh when it is imported; Marten never uses DSA keys. Only this warning is filtered ([#115](https://github.com/DTroczyk/marten/issues/115)).
- A host run that cannot be stopped is no longer silent: after a timeout or shutdown Marten checks on the host whether the run's process group has ended, and if not (e.g. a command run as root through `sudo`, which the SSH user may not signal) the run log gets a `marten:` line and the app log a warning that the command may still be running there. The host setup guide explains which commands run through `sudo` Marten cannot stop and that losing the SSH session can kill them with SIGPIPE before their cleanup, and recommends a root-owned wrapper in `sudoers` that keeps reading their output ([#128](https://github.com/DTroczyk/marten/issues/128)).

## [0.1.1] - 2026-12-23

Fixes found in a review of 0.1.0. Upgrading is recommended: the first entry is a security fix.

### Security

- `PUID` or `PGID` written with leading zeros (`00`, `000`) passed the root check, so the app ran as uid 0. The values are now normalised before the check, and 0 or a value out of range stops the container ([#100](https://github.com/DTroczyk/marten/issues/100)).

### Changed

- The app now runs with `PGID` as its only group: supplementary groups of an existing account with the same uid (e.g. `www-data` for `PUID=33`) are no longer added. Starting the container with `--user …:0` is refused ([#100](https://github.com/DTroczyk/marten/issues/100)).

### Fixed

- The Seq sink counts only 2xx answers as delivered. A redirect (e.g. http→https behind a reverse proxy) used to drop events without a warning; now the batch stays buffered, is retried, and a warning names the redirect target. Redirects are not followed ([#104](https://github.com/DTroczyk/marten/issues/104)).
- An open live-log page no longer blocks stopping the container: live-log streams end when the shutdown starts, so active runs are interrupted gracefully (SIGTERM, then SIGKILL after 3 s) instead of the container being killed after 10 s. The example `compose.yaml` sets `stop_grace_period: 1m` to leave time for stopping host runs over SSH. The last buffered lines of a run's log are no longer lost when the shutdown interrupts a run while its log is being closed ([#101](https://github.com/DTroczyk/marten/issues/101)).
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

[Unreleased]: https://github.com/DTroczyk/marten/compare/v0.3.0...HEAD
[0.3.0]: https://github.com/DTroczyk/marten/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/DTroczyk/marten/compare/v0.1.2...v0.2.0
[0.1.2]: https://github.com/DTroczyk/marten/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/DTroczyk/marten/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/DTroczyk/marten/releases/tag/v0.1.0
