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

### Non-goals

Multiple users or roles, distributed workers, visual workflow builders, dependencies between jobs (DAGs), telemetry.

## 2. Architecture

One container with four parts:

- **Web panel** (FastAPI + Jinja2 + htmx): login, script list, run form, run history, live log view.
- **Scheduler**: evaluates cron expressions from manifests and one-time runs from the database; enqueues runs.
- **Executor**: starts the process locally (`uv run` / `bash`) or on the host over SSH; streams output; enforces timeouts and concurrency.
- **Storage**: SQLite for state; files for logs and run outputs.

External services: the Docker host (SSH), configured event sinks such as Seq (HTTP), and anything scripts themselves call (e.g. Ollama).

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

1. **Trigger**: manual (UI), cron, one-time, or webhook (M2).
2. A run row is created. The concurrency policy is checked: if the script is already running, the new run is skipped (`skip`) or waits (`queue`).
3. Event `RunStarted`.
4. Process start:
   - local `.py` → `uv run <command>`; local `.sh` → `bash <command>`; working directory = the script folder;
   - host → the `run.command` over SSH as the configured user.
5. stdout and stderr are streamed line by line to the log file, to connected browsers (SSE) and as `RunOutput` events.
6. End: exit code and duration recorded; event `RunFinished`, `RunFailed` or `RunTimedOut`. On timeout the whole process group (or the remote command) is terminated: SIGTERM, then SIGKILL after 10 s.
7. Retention: runs beyond `keep_runs` for that script are deleted (database row, log file and outputs).

If the app restarts, runs that were in progress are marked `interrupted`. Missed cron runs are **not** caught up.

## 4. Script manifest (`script.yaml`)

The script id is the folder name (lowercase letters, digits, `-`, `_`).

### Local script

```yaml
name: Recipes from links
description: Fetches recipes and converts them to my format
run:
  target: local            # local | host
  command: main.py         # .py → uv run, .sh → bash
params:
  - name: links
    label: Links (one per line)
    type: textarea
    required: true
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
| `run.target` | yes | | `local` or `host` |
| `run.command` | yes | | local: path relative to the folder; host: full command line |
| `params` | no | `[]` | list, see below |
| `schedule.cron` | no | `null` | 5-field cron, evaluated in the configured timezone |
| `timeout` | no | `1h` | duration: `30s`, `15m`, `2h` |
| `keep_runs` | no | `KEEP_RUNS_DEFAULT` | 1–100 |
| `concurrency` | no | `skip` | `skip` or `queue` |
| `secrets` | no | `[]` | names of keys from `secrets.env` to inject |

Parameter types: `text`, `textarea`, `number`, `checkbox`, `select` (with `options`). Each parameter has `name` (`[a-z][a-z0-9_]*`), `label`, `type`, optional `required`, `default`, `help`.

Invalid manifests do not crash the app: the script is listed with its validation errors and cannot be run.

### Environment passed to scripts

| Variable | Value |
| --- | --- |
| `PARAM_<NAME>` | parameter value (uppercased name); checkbox → `true`/`false` |
| `RUN_ID` | run id |
| `RUN_TRIGGER` | `manual`, `cron`, `once`, `webhook` |
| `RUN_OUTPUT_DIR` | local runs only: folder whose files are shown in the UI |
| secrets | only those listed in `secrets` |

For host runs, parameters and `RUN_*` values are prepended to the command as `KEY=<shlex-quoted value>`. Secrets are not sent to the host in v1.

Python dependencies are declared with PEP 723 inline metadata in the script; `uv` caches them in `/data/uv-cache`.

## 5. Logs and event sinks

Local logs: one file per run, at most `keep_runs` runs per script, each log truncated to the last 5 MB. They are always kept, whether or not any event sink is configured.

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
| `RunSkipped` | Warning | `Run of {Script} skipped: already running` |
| `AppError` | Error | exception with stack trace |
| `LoginFailed` | Warning | `Failed login from {ClientIp}` |

Common properties on every event: `Application`, `Script`, `RunId`, `Trigger`, `Target`. Every event also carries a UTC timestamp and, for `AppError`, the exception.

### Dispatcher

A shared dispatcher sits between the app and the sinks, so every sink behaves the same:

- Secret values are masked before events are built; sinks never see unmasked values.
- Events are delivered to each sink in batches every 1–2 s.
- Each sink has its own bounded in-memory buffer (oldest dropped first, with a dropped-event counter written to the app log) and retries while its target is unavailable. One slow or failing sink does not delay the others.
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
| `APP_PASSWORD_HASH` | yes | argon2 hash; a CLI command generates it |
| `APP_SECRET_KEY` | yes | session signing |
| `TZ` | no | default `UTC`; used for cron and display |
| `DEFAULT_LANGUAGE` | no | default `en`; UI language when neither the language cookie nor `Accept-Language` matches a supported language (§10) |
| `SCRIPTS_DIR` / `DATA_DIR` / `CONFIG_DIR` | no | defaults `/scripts`, `/data`, `/config` |
| `KEEP_RUNS_DEFAULT` | no | default `3` |
| `EVENT_SINKS` | no | comma-separated event sinks, e.g. `seq`; default empty (no central logging) |
| `SEQ_URL`, `SEQ_API_KEY` | when `seq` is in `EVENT_SINKS` | `SEQ_URL` required; `SEQ_API_KEY` optional |
| `SSH_HOST`, `SSH_PORT`, `SSH_USER` | for host scripts | |
| `SSH_KEY_PATH`, `SSH_KNOWN_HOSTS_PATH` | no | defaults under `/config/ssh/` |
| `NTFY_URL` | no | M2 |
| `SESSION_MAX_AGE` | no | default 7 days |

## 7. Security model

The panel executes arbitrary code by design. It is protected by access control, not by inspecting scripts. The README states clearly: LAN or VPN only, never exposed directly to the internet.

- **Login**: one account, argon2 hash, signed session cookie (`HttpOnly`, `SameSite=Strict`, `Secure` when behind HTTPS), CSRF tokens on all state-changing requests, rate limit (5 failures per 15 minutes per IP), logout.
- **Container**: non-root user, no `privileged`, no Docker socket; only `/scripts`, `/config`, `/data` mounted.
- **SSH to host**: dedicated host user (e.g. `runner`) and a key used only by the app. Recommended `authorized_keys` options: `from="<docker network>",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding`. Root only for specific scripts via `sudoers`. Host key pinned.
- **Secrets**: stored in `secrets.env`, injected only when listed in the manifest, masked in logs and events.
- **Script checks** (M2): `shellcheck` for `.sh`, `ruff` for `.py`, results shown in the editor; informational, not blocking.

## 8. UI (pages)

- Login.
- Language switcher on every page, including the login page (§10).
- Scripts: list with status of the last run, next scheduled run, "Run" button.
- Script detail: description, parameter form, schedule, one-time run form (date/time), run history.
- Run detail: status, trigger, timings, exit code, live log (SSE), output files (M2).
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
