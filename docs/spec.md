# Specification

Status: draft for v0.1–v1.0. Changes to this document go through a PR; changes to the public contracts (the `script.yaml` format, event names and properties, environment variables passed to scripts) also need an ADR.

## 1. Goal

A lightweight, self-hosted web panel for running Python and shell scripts, with scheduling, per-run logs and optional reporting to a central logging system (Seq first). Built primarily for its maintainer's homelab, ready for public release.

### Must have

- Browser UI that works well on a phone.
- Multilingual UI: English and Polish, with more languages addable later without code changes (§10).
- Manual runs (with parameters), cron schedules and one-time runs at a given date and time.
- A script is a folder with any number of files (e.g. prompt files for an LLM).
- Scripts run locally inside the container or on the Docker host over SSH.
- The last N runs per script are kept locally (default 3); all output can be sent to a central logging system through pluggable event sinks (§5).
- Start, end, duration and failure of every run are reported as events.
- Delivered as a Docker image with a docker compose example; single account with login; intended for LAN/VPN access only.
- Fits existing self-hosted setups instead of assuming one tool: reverse proxy subpath and authentication, Docker secrets, `PUID`/`PGID`, pluggable central logging and notifications (§11).

### Non-goals

Multiple users or roles, distributed workers, visual workflow builders, dependencies between jobs (DAGs), telemetry.

## 2. Architecture

One container with four parts:

- **Web panel** (FastAPI + Jinja2 + htmx): login, script list, run form, run history, live log view.
- **Scheduler**: evaluates cron expressions from manifests and one-time runs from the database; enqueues runs.
- **Executor**: starts the process locally (`uv run` / `bash`) or on the host over SSH; streams output; enforces timeouts and concurrency.
- **Storage**: SQLite for state; files for logs and run outputs.

External services: the Docker host (SSH), configured event sinks such as Seq (HTTP), notification services via Apprise (M2), and anything scripts themselves call (e.g. Ollama).

### Source of truth

- Script definitions: the `/scripts` folder (a Git repository, see §9).
- Secrets: `/config/secrets.env`.
- SQLite: runs, their status and timings, one-time scheduled runs, login attempts. Nothing in the database is needed to reconstruct script definitions.

### Directory layout inside the container

```
/scripts                     # mounted from the host, a Git repository
  recipes/
    script.yaml
    main.py
    prompts/convert.md
/config
  secrets.env
  ssh/id_ed25519             # key used only by this app
  ssh/known_hosts
/data
  app.db
  runs/<script-id>/<run-id>/log.txt
  runs/<script-id>/<run-id>/output/
```

## 3. Run lifecycle

1. **Trigger**: manual (UI), cron, one-time, or webhook (M2). "Run again" on a run's page is a manual run with that run's stored parameters, checked against the current `script.yaml` like any other request: values that no longer fit are reported and start nothing (they are never dropped or replaced by defaults).
2. The request is checked (valid manifest, known parameters of the right type, every listed secret available); a rejected request creates no run. A run row is created. The concurrency policy is checked: if the script is already running, the new run is skipped (`skip`) or waits (`queue`).
   - `skip`: the run is recorded with status `skipped` (with its trigger and parameters, never started) and event `RunSkipped` is emitted. A script counts as running while it has a `running` or `queued` run.
   - `queue`: the run is recorded `queued` and starts when every earlier run of the script has ended, in the order the requests arrived. It keeps the `script.yaml` it was checked against, but its secrets are read again when it starts, so edits made meanwhile apply; a secret missing by then fails the run (`RunFailed`, exit code 127). A queued run that cannot be started because of an unexpected error (step 6) gets `RunFailed` without `RunStarted`. On shutdown, queued runs are marked `interrupted` and never start. A queued run can be stopped (taken out of the queue, ADR 0011): it never starts, is recorded `stopped` without a start time and gets `RunStopped` with `DurationMs` 0 and no `RunStarted`; the runs queued behind it keep their order and still start only after the run before it has ended.
   - Runs of different scripts run in parallel.
3. Event `RunStarted` (for a queued run: when it starts).
4. Process start:
   - local `.py` → `uv run --no-project <command>` (a `pyproject.toml` in the scripts folder is ignored; dependencies come from PEP 723 metadata); local `.sh` → `bash <command>`; working directory = the script folder;
   - host → the `run.command` over SSH to the named host, as its configured user, interpreted by that user's login shell in a new process group (started with `setsid`). No terminal is allocated and standard input is empty.
5. stdout and stderr are streamed line by line to the log file, to connected browsers (SSE) and as `RunOutput` events.
6. End: exit code and duration recorded; event `RunFinished`, `RunFailed`, `RunTimedOut` or `RunStopped`. On timeout the whole process group is terminated: SIGTERM, then SIGKILL after 10 s. A run can also be stopped by the owner (ADR 0011): the run log gets the line `marten: stopped from the panel`, the process group is terminated exactly as on timeout (including the check for host processes left running) and the run is recorded `stopped` with `RunStopped`; its exit status is recorded as for a timed-out run. For a host run stopped before the command has reported its process group (right after the start), the executor first waits up to 5 s for the group; if it is still unknown then, only the channel is closed, the command may keep running on the host, and the run log says so. If the run ends on its own while the stop is in progress (also when it has exited by the time the signal reaches it), its real result is kept and no `RunStopped` is emitted. A stop that arrives after a queued run has left the queue but before its process starts lets the process start and stops it at once, so the run gets `RunStarted`, then `RunStopped`; a second stop request changes nothing, and during shutdown stop requests are refused (the run ends `interrupted`). A timed-out run records the exit status the command reported, as for any run: a command killed by signal n records -n (for host runs the remote shell reports this as 128+n, which is recorded as -n), and a script that traps SIGTERM and exits 0 records 0; only if no status arrives is the negative number of the last signal sent recorded. For host scripts the remote process group is signalled with `kill` over a second channel of the same SSH connection. Processes a script leaves running in its process group are killed when it exits (local and host alike); a process that leaves the group (e.g. with `setsid`, or a background job of a shell with job control enabled) is not. Host processes the SSH user may not signal (e.g. a command run as root through `sudo`, which passes SIGTERM on but cannot pass SIGKILL) can survive the signals: after signalling, the executor checks on the host whether the group has ended and, if not, writes a `marten:` line to the run log and a warning to the app log saying the command may still be running there. A run that cannot start records exit code 127 and a `marten:` line on stderr explaining why (for host scripts also: host unreachable, host key not pinned or changed, key rejected); a host run whose SSH connection is lost records 255, as `ssh` does. An unexpected error in Marten itself (a bug, or e.g. the run folder cannot be created) fails the run the same way: exit code 127, the line `marten: internal error` on stderr and `RunFailed`. The error itself, which may contain secrets, is never written to the run log or run events; it goes to the app log, and so with its stack trace into an `AppError` event. If the run had already ended when recording its result fails, recording is tried once more and the real result is kept; if that fails too, the run stays `running` until the next start of the app marks it `interrupted`. A queued run that fails this way while being started gets `RunFailed` without `RunStarted`.
7. Retention: runs beyond `keep_runs` for that script are deleted (database row, log file and outputs). Skipped runs count like any other finished run; unfinished (`running`, `queued`) runs are never deleted.

If the app stops, runs in progress and queued runs are marked `interrupted` and their process groups get SIGTERM, then SIGKILL after 3 s; open live-log streams end when the shutdown starts, so they do not delay it. Runs that the app could not mark (e.g. after a crash) are marked `interrupted` at the next start. Missed cron runs are **not** caught up.

Run statuses: `queued` and `running` while a run has not ended; then one final status: `succeeded`, `failed`, `timed_out`, `stopped` (stopped by the owner, or taken out of the queue), `skipped` or `interrupted` (the app stopped or crashed while the run was active).

### Scheduling

- **Cron** (`schedule.cron`) is evaluated against the wall clock in `TZ`. A cron run is a run with trigger `cron` and the parameters' defaults, requested like any other run, so the concurrency policy applies; a request that is refused (e.g. a required parameter without a default) creates no run and is written to the app log.
- **Daylight saving time** (see the `schedule.cron` row in §4): a time in the hour skipped in spring is shifted forward by the gap (in Europe/Warsaw, `30 2 * * *` runs at 03:30 on that day, also when the app starts or the schedule changes between 03:00 and 03:30; frequent schedules continue at 03:00). A time in the hour repeated in autumn fires only on its first occurrence, unless the hour field is `*`: such expressions follow real time and also fire in the repeated hour (`*/15 * * * *` keeps firing every 15 minutes).
- **One-time runs** are created for a script with a date, a time and parameters (the date and time are read in `TZ`, at most 100 years ahead; a time skipped by a daylight saving change is moved forward by the gap, a repeated time means its first occurrence), and can be cancelled while `pending`. Parameters are checked when the run is created and again when it starts. A one-time run is a run with trigger `once`; when it starts it becomes `started` and points to its run (which may itself be `skipped` by the concurrency policy). A one-time run whose request is refused when it falls due (script removed or invalid, parameters no longer valid, secret missing) is marked `skipped` with the reason.
- **Missed runs are not caught up.** One-time runs that fell due while the app was down are marked `skipped` at startup (reason: Marten was not running at the scheduled time). A cron or one-time run that the scheduler reaches more than 1 minute late (e.g. after the host was suspended) is not started either: missed cron times are logged as one warning, the one-time run is marked `skipped`. Every cron time within that minute still fires once. If the system clock is set back, nothing fires until it reaches the next time computed before the change again.
- **Changes** to manifests apply without a restart: a new or changed `schedule.cron` is evaluated from the moment of the reload, an unchanged one keeps its next time, and a script that is removed or whose manifest becomes invalid has no schedule.
- The **next run** of a script is the earlier of its next cron time and its earliest pending one-time run; a script with an invalid manifest shows none. The script detail page lists pending one-time runs (each can be cancelled) and the latest skipped ones with their reason.
- Times are stored in UTC and converted to `TZ` only for display and cron evaluation. The scheduler re-reads the clock at least once a minute, so a change of the system clock is noticed within a minute.

## 4. Script manifest (`script.yaml`)

The script id is the folder name (lowercase letters, digits, `-`, `_`).

### Local script

```yaml
name: Recipes from links
description: Fetches recipes and converts them to my format
run:
  target: local            # local | <host name>, e.g. host
  command: main.py         # .py → uv run, .sh → bash
params:
  - name: links
    label: Links (one per line)
    type: textarea
    required: true
  - name: first_number
    label: Number of the first recipe
    type: number
    default: 1
    help: Recipe headings are numbered from this number up
  - name: model
    label: Ollama model
    type: text
    default: qwen3:4b-instruct
    help: Normalises every recipe and reads pages without schema.org recipe data
schedule:
  cron: null               # e.g. "30 2 * * *"
timeout: 2h
keep_runs: 3
concurrency: skip          # skip | queue
secrets: [OLLAMA_URL]
```

### Host script

```yaml
name: Backup offsite
run:
  target: host
  command: /opt/scripts/backup.sh --offsite
params:
  - name: disks_connected
    label: Offsite disks connected
    type: checkbox
    required: true
timeout: 6h
keep_runs: 5
```

### Fields

| Field | Required | Default | Notes |
| --- | --- | --- | --- |
| `name` | yes | | display name |
| `description` | no | | |
| `run.target` | yes | | `local` or the name of a configured host; the host set up with `SSH_*` is named `host` (§11) |
| `run.command` | yes | | local: path relative to the folder; host: full command line |
| `params` | no | `[]` | list, see below |
| `schedule.cron` | no | `null` | 5-field cron, evaluated in the configured timezone. On a daylight saving change, a local time that is skipped fires later by the length of the gap (02:30 fires at 03:30) and a local time that repeats fires once, at its first occurrence, unless the hour field is `*`: such expressions follow real time and also fire in the repeated hour (`*/15 * * * *` keeps firing every 15 minutes) |
| `timeout` | no | `1h` | duration: `30s`, `15m`, `2h` |
| `keep_runs` | no | `KEEP_RUNS_DEFAULT` | 1–100 |
| `concurrency` | no | `skip` | `skip` or `queue` |
| `secrets` | no | `[]` | names of keys from `secrets.env` to inject; local scripts only in v1: a host script that lists secrets is invalid (ADR 0010) |
| `notify` | no | `true` | M2: send a notification when a run fails or times out (§11) |

Host names follow `[a-z][a-z0-9_-]*`; `local` is reserved. Unknown fields are rejected, so new fields can be added later without ambiguity.

Parameter types: `text`, `textarea`, `number`, `checkbox`, `select` (with `options`). Each parameter has `name` (`[a-z][a-z0-9_]*`), `label`, `type`, optional `required`, `default`, `help`.

Parameter values are checked the same way for every trigger, and every problem is reported at once (in the run form, next to its field). A parameter that is not given takes its `default` (scheduled runs always use the defaults); an optional parameter with neither, or given blank text, gets an empty value (a checkbox: `false`). A required parameter must have a non-blank value, and a required checkbox must be checked; so a script with `schedule.cron` may only have a required checkbox with `default: true`. A `number` is an integer or a decimal written with `.` (`3`, `-2`, `2.5`, `1e3`); a decimal is passed in Python's notation (`1e3` → `1000.0`, `2.50` → `2.5`), and infinite values are rejected (also as a `default`). A `select` value must be one of its `options`. Text must not contain NUL characters or lone surrogates (U+D800 to U+DFFF, possible through escapes such as `"\ud800"`; also in a `default` or an option) and is at most 32 KiB (UTF-8); all values of a run are at most 64 KiB together. In the run form an unchecked checkbox is `false` whatever its default, an empty field gives an empty value (not the default), a number has at most 64 characters, and line breaks in a `textarea` are sent as `\n`.

Invalid manifests do not crash the app: the script is listed with its validation errors and cannot be run.

### Environment passed to scripts

| Variable | Value |
| --- | --- |
| `PARAM_<NAME>` | parameter value (uppercased name); checkbox → `true`/`false` |
| `RUN_ID` | run id |
| `RUN_TRIGGER` | `manual`, `cron`, `once`, `webhook` |
| `RUN_OUTPUT_DIR` | local runs only: folder whose files are shown in the UI |
| secrets | local runs only: those listed in `secrets` |

Local scripts run as the app's user, so they are trusted code: they can read `/config/secrets.env` and `/data`, though not the app's own environment (§7). Nothing else from the app's environment reaches a local script except `PATH`, `HOME`, `LANG` and `LC_ALL`; `PATH` never includes the app's own virtualenv. `TZ` is set to the configured time zone, `UV_CACHE_DIR` to `/data/uv-cache` and `UV_PYTHON_DOWNLOADS` to `never` (scripts use the Python in the image). `TZ`, `UV_CACHE_DIR`, `UV_PYTHON_DOWNLOADS`, `RUN_*` and `PARAM_*` are reserved: a run whose listed secrets use these names is refused.

`secrets.env` holds one `KEY=VALUE` per line; blank lines and lines starting with `#` are ignored, one pair of surrounding single or double quotes is removed, and there is no interpolation or escaping. It is read at every run start, so edits apply without a restart. A listed secret that is missing makes the run fail to start with an error naming the key.

For host runs, parameters and `RUN_*` values (`RUN_ID`, `RUN_TRIGGER`; there is no `RUN_OUTPUT_DIR`) are prepended to the command as `KEY=<shlex-quoted value>`. Secrets and the app's own environment are not sent to the host in v1, so host scripts get no secrets: a host script whose `secrets` list is not empty is rejected as an invalid manifest (an empty list is fine). The host needs a POSIX-compatible login shell for the SSH user (`sh`, `bash`, `dash`, `zsh`), `setsid` (util-linux, present on common Linux distributions) and `kill`; the remote command runs in its own process group so that a timeout or shutdown can end it with everything it started. Parameter values travel in the remote command line, so other users on the host can see them (`ps`, `/proc`) while the run lasts: do not put sensitive data in parameters of host scripts. The whole remote command may be at most 120 KiB (Linux limits one argument to 128 KiB, and quoting can make values longer); a longer one fails the run before connecting, with exit code 127.

Python dependencies are declared with PEP 723 inline metadata in the script; `uv` caches them in `/data/uv-cache`.

## 5. Logs and event sinks

Local logs: one file per run, at most `keep_runs` runs per script, each log truncated to the last 5 MB. They are always kept, whether or not any event sink is configured.

- Format: one line per output line, `2026-12-11T10:00:00.123Z out | text` (UTC timestamp with milliseconds, `out` for stdout, `err` for stderr). Lines are masked before they are written. Errors from Marten itself (e.g. a process that cannot start) appear as `err` lines starting with `marten:`.
- Size: a log that grows past 10 MB during a run, or is larger than 5 MB when the run ends, keeps only its last 5 MB, starting at a whole line, after the line `[log truncated: earlier output removed]`.
- Skipped runs never start and have no log file.
- Retention (§3 step 7) keeps the runs that ended most recently, so a run that has just ended is kept even if runs were skipped while it ran.
- The run detail page follows an active run's log through Server-Sent Events (`GET {BASE_PATH}/runs/<run-id>/log/stream`: `log` events with log lines as JSON `[time, at, stderr, text]` lists, then `end` with the final status). The page shows each line's local time (`HH:MM:SS`) and text in columns and highlights `err` lines; the log file keeps its format.

Central logging is optional and not tied to one product. The app emits its own events (below); **event sinks** deliver them to external systems. `EVENT_SINKS` selects zero or more sinks; with none, no events leave the app. v0.1 ships one sink, `seq`; others (e.g. OpenTelemetry/OTLP, JSON lines on stdout) can be added later (ADR 0007).

### Events

Event names, levels, message templates and properties are a public contract, independent of any sink.

| Event (`EventType`) | Level | Message template |
| --- | --- | --- |
| `RunStarted` | Information | `Run {RunId} of {Script} started by {Trigger}` |
| `RunOutput` (stdout) | Information | `{Line}` |
| `RunOutput` (stderr) | Warning | `{Line}` |
| `RunFinished` | Information | `Run {RunId} of {Script} finished in {DurationMs} ms` |
| `RunFailed` | Error | `Run {RunId} of {Script} failed with exit code {ExitCode} after {DurationMs} ms` |
| `RunTimedOut` | Error | `Run {RunId} of {Script} timed out after {DurationMs} ms` |
| `RunStopped` | Warning | `Run {RunId} of {Script} stopped after {DurationMs} ms` |
| `RunSkipped` | Warning | `Run of {Script} skipped: already running` |
| `AppError` | Error | exception with stack trace |
| `LoginFailed` | Warning | `Failed login from {ClientIp}` |

Common properties on every event: `Application`, `Script`, `RunId`, `Trigger`, `Target`. Every event also carries a UTC timestamp and, for `AppError`, the exception.

### Dispatcher

A shared dispatcher sits between the app and the sinks, so every sink behaves the same:

- Secret values are masked before events are built; sinks never see unmasked values. Values shorter than 4 characters cannot be masked (they would garble ordinary text), so such secret settings are rejected at startup and such script secrets stop the run before it starts. `AppError` events, like the app log on stderr, are masked with the app's secret settings and with the secrets of every run that is queued or running when the error is logged (a run holds its values from when they are read until it has ended), because an error raised while a run is prepared or executed may quote them. A script secret is not masked in an error logged while no run of the script is active, e.g. an error raised by the secrets provider while it reads `secrets.env`; the provider's own errors never quote values. While a run is active, each of its secrets (4 characters or more) is masked in every app log line and traceback, so a short value such as `prod` can also hide unrelated words in the app log.
- Events are delivered to each sink in batches every 1–2 s; a batch is bounded by the number of events and by their approximate size.
- Each sink has its own in-memory buffer, bounded both by the number of events and by their approximate size (oldest dropped first, with a dropped-event counter written to the app log) and retries while its target is unavailable. One slow or failing sink does not delay the others.
- Sink problems never fail a run and never block the event loop.

### Sinks

A sink implements one small interface: it receives a batch of events, converts them to its target's format and sends them. Adding a sink means adding one module under `events/sinks/`, registering its name, and adding its settings with their own prefix; no other code changes.

At startup, an unknown name in `EVENT_SINKS` or a listed sink with missing required settings stops the app with a clear error.

#### `seq`

- CLEF over HTTP: `POST {SEQ_URL}/api/events/raw?clef`, header `X-Seq-ApiKey` when `SEQ_API_KEY` is set.
- Mapping: `@t` timestamp, `@mt` message template, `@l` level, `@x` exception, `EventType` and all properties as top-level fields.

## 6. Configuration (environment variables)

| Variable | Required | Notes |
| --- | --- | --- |
| `AUTH_MODE` | no | `password` (default) or `proxy` (§7, M2) |
| `APP_PASSWORD_HASH` | in `password` mode | argon2 hash; generate it with `python -m marten hash-password` (prompts twice; `--stdin` reads one line from standard input) |
| `APP_SECRET_KEY` | yes | session and CSRF signing; at least 32 characters |
| `AUTH_PROXY_HEADER` | no | `proxy` mode: header carrying the authenticated user, default `Remote-User` |
| `AUTH_PROXY_LOGOUT_URL` | no | `proxy` mode: where the Logout link points (the proxy's logout) |
| `TRUSTED_PROXIES` | in `proxy` mode | comma-separated IPs/CIDRs of reverse proxies whose `X-Forwarded-*` and identity headers are trusted; default empty |
| `BASE_PATH` | no | path prefix when served under a subpath, e.g. `/marten`; default empty. All routes, including `/health`, live under it; the reverse proxy forwards the path unchanged (no prefix stripping) |
| `PUBLIC_URL` | no | external address of the panel including `BASE_PATH`, e.g. `https://home.example/marten`; used for links in notifications (M2) |
| `TZ` | no | default `UTC`; used for cron and display |
| `DEFAULT_LANGUAGE` | no | default `en`; UI language when neither the language cookie nor `Accept-Language` matches a supported language (§10) |
| `SCRIPTS_DIR` / `DATA_DIR` / `CONFIG_DIR` | no | defaults `/scripts`, `/data`, `/config` |
| `KEEP_RUNS_DEFAULT` | no | default `3` |
| `EVENT_SINKS` | no | comma-separated event sinks, e.g. `seq`; default empty (no central logging) |
| `SEQ_URL`, `SEQ_API_KEY` | when `seq` is in `EVENT_SINKS` | `SEQ_URL` required; `SEQ_API_KEY` optional, at least 4 characters (shorter values could not be masked) |
| `SSH_HOST`, `SSH_PORT`, `SSH_USER` | for host scripts | define the host named `host` |
| `SSH_KEY_PATH`, `SSH_KNOWN_HOSTS_PATH` | no | defaults under `/config/ssh/` |
| `NOTIFY_URLS` | no | M2: comma-separated [Apprise](https://github.com/caronc/apprise) URLs, e.g. `discord://<webhook_id>/<webhook_token>`; notifications disabled when empty |
| `SESSION_MAX_AGE` | no | duration such as `12h` or `7d`; default `7d` |
| `SESSION_COOKIE_SECURE` | no | `auto` (default), `true` or `false`: whether the session cookie gets the `Secure` attribute. `auto` sets it when the request arrived over HTTPS, judged by the request scheme or by `X-Forwarded-Proto` from a peer in `TRUSTED_PROXIES` |
| `PUID`, `PGID` | no | image only: user and group id the app runs as, default `1000` (§7) |

**Secrets from files.** Every secret setting (`APP_PASSWORD_HASH`, `APP_SECRET_KEY`, `SEQ_API_KEY`, `NOTIFY_URLS`) can instead be given as `<NAME>_FILE` with the path of a file holding the value, e.g. `APP_SECRET_KEY_FILE=/run/secrets/marten_secret_key` (Docker/Compose secrets). Setting both `<NAME>` and `<NAME>_FILE` is a startup error. Secret settings are never logged or shown.

## 7. Security model

The panel executes arbitrary code by design. It is protected by access control, not by inspecting scripts. The README states clearly: LAN or VPN only, never exposed directly to the internet.

- **Login** (`AUTH_MODE=password`): one account, argon2 hash, signed session cookie (`HttpOnly`, `SameSite=Strict`, `Secure` over HTTPS or as set by `SESSION_COOKIE_SECURE`, `Path` = `BASE_PATH`, expires after `SESSION_MAX_AGE`; signed with `APP_SECRET_KEY` and bound to `APP_PASSWORD_HASH`, so changing either signs out every session), CSRF tokens on all state-changing requests (form field `csrf_token` or header `X-CSRF-Token` for htmx; the login form keeps its token in a separate cookie valid for one hour, so opening the login page never replaces a session; a request with a missing or wrong token is rejected with 403 before anything is done: an expired login form is shown again with a new token, another form posted by the browser gets a translated "Form expired" page linking back to the same-origin page it came from, and htmx and other requests get a JSON error), rate limit (5 failures per 15 minutes per client: its IPv4 address, or its /64 network for IPv6, an IPv4-mapped IPv6 address counting as its IPv4 address; a holder of a larger IPv6 prefix (a /56, a /48, 6to4) still gets one count per /64 it uses; a successful login does not reset the count; login attempts are processed one at a time; a rate-limited client gets 429 before it queues, each client may have only one attempt waiting or in progress, and when 4 attempts are already waiting, another one gets 429 with `Retry-After: 3` at once instead of queueing; there is no global failure ceiling, so others cannot lock the owner out), a 32 KiB body cap and an 8-field cap on the public forms (login, language switch); a body over the cap gets 413 (a form with too many fields gets 400) before the password check, and does not count as a login attempt, logout. Every route requires authentication except `/login`, `/health` and static assets (including `/favicon.ico`).
- **Reverse proxy authentication** (`AUTH_MODE=proxy`, M2): for setups behind Authelia, Authentik, oauth2-proxy and similar. The proxy authenticates; Marten accepts the user named in `AUTH_PROXY_HEADER` only on requests whose direct peer is in `TRUSTED_PROXIES`, and rejects every other request with 403. Still a single account: any authenticated user is the owner. CSRF protection stays on. Startup fails if `TRUSTED_PROXIES` is empty in this mode.
- **Client IP and scheme**: `X-Forwarded-For` / `X-Forwarded-Proto` are honoured only from `TRUSTED_PROXIES`; otherwise the direct peer address is used (rate limiting, logs, `LoginFailed`).
- **Response headers**: every response carries `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'`, so no other page can show the panel in a frame and trick a click on it (clickjacking). HTML pages for a signed-in user also carry `Cache-Control: no-store`, so no browser or proxy cache keeps them after signing out (they hold private data and the session's CSRF token); the login page, `/health` and static assets keep their usual caching.
- **Container**: the app process never runs as root. The image's entrypoint starts as root only to align the app user with `PUID`/`PGID` and to fix ownership of `/data`, then drops privileges before starting the app. When the container is started with an explicit non-root `user:`, the entrypoint skips this step. The app then checks at startup, before it opens the database, that `DATA_DIR` and the database files in it are writable; if not, it stops with a configuration error that names the path and the uid the app runs as. No `privileged`, no Docker socket; only `/scripts`, `/config`, `/data` mounted.
- **SSH to host**: dedicated host user (e.g. `runner`) and a key used only by the app. Recommended `authorized_keys` options: `from="<docker network>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding`. Root only for specific scripts via `sudoers`. Host key pinned: the host must be listed in `SSH_KNOWN_HOSTS_PATH` (as `[address]:port` for a port other than 22); an unknown or changed key refuses the connection. Only the app's key (`SSH_KEY_PATH`, without a passphrase) is used: no SSH agent, passwords or `~/.ssh/config`. Parameter values of host runs are part of the remote command line and visible to other users on the host (§4).
- **Secrets**: stored in `secrets.env`, injected only when listed in the manifest, masked in logs and events, including the app log and `AppError` events while the script has an active run.
- **Scripts and the app**: local scripts run as the app's user. On Linux the app process is marked non-dumpable at startup, so scripts cannot read its environment or memory through `/proc`. They can still read `/config/secrets.env` (every script's secrets) and `/data`; per-script isolation (a separate user for scripts) is planned. Treat every script as trusted code.
- **Script checks** (M2): `shellcheck` for `.sh`, `ruff` for `.py`, results shown in the editor; informational, not blocking.

## 8. UI (pages)

- Login.
- Language switcher on every page, including the login page (§10).
- The running version ("Marten 0.3.0") in the footer of every page for signed-in users; the login page and other pages for visitors who are not signed in do not show it.
- Scripts: list with status of the last run, next scheduled run, "Run" button.
- Script detail: description, parameter form, schedule, one-time run form (date/time), run history. Running and queued runs in the history have a small "Stop" button.
- Runs: every run, newest first, filtered by script and status (query parameters, so filters work without JavaScript), paged by run id ("Older runs").
- Run detail: status, trigger, target, parameters, timings, exit code, live log (SSE), "Run again with the same parameters", output files. While the run is `running` or `queued` it has a "Stop" button. Parameter values (here and in pending one-time runs) are shown with the script's current secret values and the app's secret settings masked; when those cannot be read (the script is gone, its `script.yaml` is invalid, `secrets.env` cannot be read, a secret is too short to be masked), the values are hidden.
- Stopping a run (ADR 0011): the "Stop" button is a CSRF-protected form posted to `POST /runs/{id}/stop`. With JavaScript, htmx asks for a confirmation first ("Stop this run?", for running and queued runs alike, as a queued run may start before the answer) and reloads the page; without it the form is posted at once and leads to the run page. Once a stop is requested the page shows "Stopping…" instead of the button until the run has ended; the run page then reloads with the final status (usually `stopped`) and the script page shows it at its next refresh. During app shutdown a stop is refused (503) and the run ends `interrupted`.
- Output files (local runs): the files in the run's `RUN_OUTPUT_DIR`, subfolders included, with size and time of the last change (at most 200, sorted by path; symbolic links and special files are left out). Files with a text suffix (`.md`, `.txt`, `.log`, `.json`, `.csv`, `.yaml`, ...) up to 1 MiB that are valid UTF-8 get a preview page with a "Copy" button; the preview is plain text (Markdown is not rendered), with secrets masked like parameter values and hidden when they cannot be masked. Every file can be downloaded as it is (not masked). Paths are checked to stay inside the output folder without following symbolic links. While a run is active the list shows the files at the time the page loads.
- Editor (M2): files of a script, create from template, Git history.

Mobile-first: everything usable on a 380 px wide screen.

## 9. Scripts repository (M2)

`/scripts` is a single Git repository. Every save in the editor creates a commit (`Update recipes/main.py via web editor`). History is shown per script folder; a previous version can be restored. Pushing to a remote is optional and configured by the user.

## 10. Internationalization

The UI is available in English (`en`) and Polish (`pl`) from v0.1. English is the source language.

- **Mechanism**: gettext message catalogs (`.po`) managed with Babel; templates use the Jinja2 i18n extension (`{% trans %}`, `_()`), Python code uses `gettext` / `ngettext`. Plural forms follow each language's rules (Polish has three).
- **Adding a language** means adding a catalog under `src/marten/locales/<lang>/LC_MESSAGES/messages.po`; the list of supported languages is derived from the catalogs present. No code changes are needed.
- **Language resolution**, first match wins:
  1. the `marten_lang` cookie, set by the language switcher;
  2. the browser's `Accept-Language` header;
  3. `DEFAULT_LANGUAGE` (default `en`).
- **Switcher**: available on every page, including the login page. Changing the language is a POST request (CSRF-protected) that sets the cookie and redirects back to the same page.
- **Formatting**: dates, times, durations and numbers shown in the UI are formatted for the active language (Babel), in the configured timezone.
- **Not translated**: events and their message templates, the app's own logs, script output, HTTP API (webhook) responses and error messages, and the content of `script.yaml` files (names, descriptions, parameter labels and help are shown as written).
- Catalogs are compiled (`.mo`) during the image build and are not committed.
- The HTML `lang` attribute matches the active language.

## 11. Integration points

Marten should fit into existing self-hosted setups instead of assuming one tool. Each integration point below is either implemented (with its milestone) or planned; for planned ones the spec fixes the constraints that keep them possible without writing code in advance (ADR 0008).

| Area | Now | Planned (backlog after v1.0) |
| --- | --- | --- |
| Central logging | event sinks, `seq` (§5) | `otlp` (OpenTelemetry), `json-stdout` |
| Notifications | Apprise URLs in `NOTIFY_URLS` (M2); Discord is the documented example | — (Apprise already covers 100+ services) |
| Authentication | password (v0.1), reverse proxy header (M2) | — |
| Reverse proxy | `BASE_PATH`, `TRUSTED_PROXIES` (v0.1) | — |
| App secrets | env vars or `<NAME>_FILE` (v0.1) | — |
| Script secrets | `secrets.env` (v0.1) | other providers: Docker secrets directory, Vault, Infisical, Bitwarden |
| Execution targets | `local` and one SSH host named `host` (v0.1) | multiple named SSH hosts in `/config/hosts.yaml` |
| Interpreters | `.py` → `uv run`, `.sh` → `bash` (v0.1) | optional `run.interpreter` (e.g. `node`, `deno`, any executable present in the image) |
| Triggers | manual, cron, one-time (v0.1), webhook (M2) | MQTT / Home Assistant |
| Metrics | — | Prometheus `/metrics`, protected by a token |
| Database | SQLite | PostgreSQL via `DATABASE_URL` |
| Container user | `PUID` / `PGID` (v0.1) | — |

### Notifications (M2)

- Sent through [Apprise](https://github.com/caronc/apprise) to every URL in `NOTIFY_URLS`, so Discord, Telegram, Slack, Gotify, ntfy, Pushover, e-mail and others work without code changes.
- Sent when a run fails or times out, unless the manifest sets `notify: false`. A run `stopped` from the panel is not notified (ADR 0011): stopping is the owner's own decision, not a failure. Content: script name, status and duration, plus a link to the run when `PUBLIC_URL` is set (scheduled runs have no request to derive the address from).
- Delivery never blocks the event loop and never fails a run; failures are written to the app log.
- `NOTIFY_URLS` contains tokens and is treated as a secret.

### Constraints that keep planned points open

- **URLs**: templates and code never build app URLs by hand; they use `url_for` / a helper that applies `BASE_PATH`.
- **Hosts**: the runner looks up a host configuration by name; nothing outside the SSH settings assumes there is only one host.
- **Interpreters**: choosing the program that runs a local script is one function (extension → argv), so `run.interpreter` is a small addition. The manifest rejects unknown fields today, so adding the field later is unambiguous.
- **Script secrets**: the runner gets secrets through a small provider interface; `secrets.env` is its first implementation.
- **Database**: no SQLite-specific SQL outside `db/` (WAL and pragmas live in `db/`); migrations must not rely on SQLite-only features.
- **Metrics and MQTT**: run state changes already flow through the event dispatcher (§5); a metrics endpoint or an MQTT publisher can subscribe to it.
