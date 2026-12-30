<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/marten-logo-dark.png">
    <img src="docs/assets/marten-logo-light.png" alt="Marten" width="420">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/DTroczyk/marten/actions/workflows/ci.yml"><img src="https://github.com/DTroczyk/marten/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License: AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/status-early-yellow" alt="Status: early">
</p>

**Marten** is a lightweight, self-hosted web panel for running your Python and shell scripts: by hand with parameters, on a cron schedule or once at a given time. Scripts run inside the container or on the Docker host over SSH. Every run keeps its log in the panel and can be reported to your central logging system (Seq first, more to come). It works well on a phone, speaks English and Polish, and fits into existing setups: reverse proxy subpaths, Docker secrets, `PUID`/`PGID`.

## Status

**Early.** v0.1.0 is the first release: it covers running scripts by hand, on a schedule and once, locally and on the host over SSH, with run history, live logs and Seq events. Expect changes before 1.0; see the [changelog](CHANGELOG.md), and follow the [roadmap](docs/roadmap.md) and the [milestones](https://github.com/DTroczyk/marten/milestones).

## Installation

Marten runs as one container, installed with Docker Compose. You need a Linux server on x86-64 (`linux/amd64`) with Docker Engine and the Compose plugin. The image is built for `linux/amd64` only: on an ARM server (arm64, e.g. a Raspberry Pi) `docker pull` fails with "no matching manifest". Multi-arch images are planned ([#36](https://github.com/DTroczyk/marten/issues/36)). Read [Security](#security) first: the panel runs arbitrary code and belongs on a trusted network only.

### 1. Get the image

Images are published to the GitHub Container Registry as `ghcr.io/dtroczyk/marten` (see [Images](#images) for the tags). The package may be private. If `docker pull` answers `denied` or `unauthorized`, log in to GHCR first with a GitHub account that has access to the package and a [personal access token (classic)](https://github.com/settings/tokens) with only the `read:packages` scope:

```sh
docker login ghcr.io -u <github-user>   # when asked for the password, paste the token
docker pull ghcr.io/dtroczyk/marten:0.3.0
```

Docker stores the login in `~/.docker/config.json` (or in a credential helper if one is configured), so `docker compose pull` works afterwards too. Use a token that can only read packages, and revoke it on GitHub when the server no longer needs it.

### 2. Create the folders

Run the steps below as the (non-root) user the app will run as: every file you create is then owned by that user and readable by the app. Only creating the base folder needs `sudo`:

```sh
sudo install -d -o "$(id -u)" -g "$(id -g)" /srv/marten   # or any folder you own
cd /srv/marten
mkdir -p scripts config data secrets
chmod 700 config secrets
id -u; id -g    # use these numbers as PUID and PGID in compose.yaml (step 4)
```

Copy [`compose.yaml`](compose.yaml) from this repository (from the tag of the version you install) into `/srv/marten`. The folders become the container's volumes:

| Host folder | In the container | Contents | Owner |
| --- | --- | --- | --- |
| `./scripts` | `/scripts` | one folder per script, each with a `script.yaml` ([docs/script-manifest.md](docs/script-manifest.md)) | you (`PUID`) |
| `./config` | `/config` | `secrets.env` (script secrets), `ssh/id_ed25519` and `ssh/known_hosts` (host scripts) | you (`PUID`); not readable by others |
| `./data` | `/data` | database `app.db`, run logs and outputs, uv cache | the app (ownership set to `PUID:PGID` at start) |

`./secrets` is not a volume: Compose mounts each file listed under `secrets:` in `compose.yaml` on its own, as `/run/secrets/<secret name>` (e.g. `./secrets/password_hash` becomes `/run/secrets/marten_password_hash`). The files keep their owner and mode from the host, so they must be readable by `PUID`.

**`PUID` and `PGID`** (default `1000`) are the user and group ids the app runs as; the container never runs the app as root. They must be positive decimal numbers (leading zeros are accepted); 0 or a value out of range stops the container. The app runs with `PGID` as its only group, without supplementary groups. Set them to your own ids printed above, so the app can read what you create. Local scripts run as this user too, so they can read `/config` and `/data`.

If you start the container with an explicit non-root `user:` instead, the entrypoint changes nothing, so `./data` and the files in it must already be writable by that user: otherwise the app stops at start with `DATA_DIR: /data is not writable`, naming the uid it runs as.

### 3. Create the password hash and the session key

Marten has one account. Its password is stored only as an argon2 hash, generated with the image itself (no Python needed on the server):

```sh
read -rs -p "Password: " MARTEN_PASSWORD; echo
printf '%s\n' "$MARTEN_PASSWORD" \
  | docker run --rm -i ghcr.io/dtroczyk/marten:0.3.0 python -m marten hash-password --stdin \
  > secrets/password_hash
unset MARTEN_PASSWORD
```

In bash, this reads the password without echoing it and without leaving it in the shell history or the process list. To be prompted twice by Marten instead, run `docker run --rm -it ghcr.io/dtroczyk/marten:0.3.0 python -m marten hash-password` and paste the printed hash (one line starting with `$argon2id$`) into `secrets/password_hash`.

The session key signs session cookies and CSRF tokens and must be at least 32 characters:

```sh
openssl rand -hex 32 > secrets/secret_key
chmod 600 secrets/password_hash secrets/secret_key
```

Changing the password (`APP_PASSWORD_HASH`) signs out every session, so a stolen session cookie stops working. Rotating the session key (`APP_SECRET_KEY`) also signs out every session, without changing the password. Both take effect when the container restarts.

### 4. Adjust `compose.yaml`

The example sets the essentials: `TZ` (used for cron schedules and display), `PUID`/`PGID`, and the secrets as `APP_PASSWORD_HASH_FILE` and `APP_SECRET_KEY_FILE`. Every secret setting (`APP_PASSWORD_HASH`, `APP_SECRET_KEY`, `SEQ_API_KEY`) can be given either directly or as `<NAME>_FILE` with the path of a file holding it; setting both is an error.

- **Image tag**: the example pins a version such as `0.3.0`, so you upgrade only when you decide to; `latest` follows the newest stable release.
- **Port**: the panel listens on port 8000. Publish it only on a trusted network, e.g. `"192.168.1.10:8000:8000"` to bind one LAN address.
- **Reverse proxy** (optional): to serve the panel under a subpath, set `BASE_PATH`, e.g. `/marten`; every route including `/health` lives under it, and the proxy forwards the path unchanged (no prefix stripping). Set `TRUSTED_PROXIES` to the proxy's address or range (comma-separated IPs or CIDRs): `X-Forwarded-For` and `X-Forwarded-Proto` are honoured only from those peers, which gives the real client address for the login rate limit and lets Marten detect HTTPS for the `Secure` cookie flag. The proxy must also pass the original `Host` header (nginx: `proxy_set_header Host $host;`; Caddy and Traefik do this by default): when a form is posted after the session expired, Marten returns to the page after sign-in only if the page's address matches the host and scheme it sees. Marten sends `X-Frame-Options: DENY` and `Content-Security-Policy: frame-ancestors 'none'` itself; a proxy that adds its own headers should not remove or replace these with weaker values.
- **Central logging** (optional): `EVENT_SINKS: seq` with `SEQ_URL` (and optionally `SEQ_API_KEY_FILE`); see [docs/event-sinks.md](docs/event-sinks.md).
- **Host scripts** (optional): `SSH_HOST`, `SSH_USER` and `extra_hosts`; follow [docs/host-ssh-setup.md](docs/host-ssh-setup.md).

Other settings (all optional):

| Variable | Default | Notes |
| --- | --- | --- |
| `DEFAULT_LANGUAGE` | `en` | UI language when the browser asks for none of the supported ones (`en`, `pl`) |
| `KEEP_RUNS_DEFAULT` | `3` | runs kept per script when its manifest sets no `keep_runs` (1–100) |
| `SESSION_MAX_AGE` | `7d` | login lifetime, e.g. `12h` or `30d` |
| `SESSION_COOKIE_SECURE` | `auto` | `auto`, `true` or `false`; `auto` sets the `Secure` flag for requests that arrived over HTTPS |
| `SCRIPTS_DIR`, `CONFIG_DIR`, `DATA_DIR` | `/scripts`, `/config`, `/data` | paths inside the container; normally left alone |

The full list is in [spec §6](docs/spec.md#6-configuration-environment-variables). An invalid configuration stops the container at startup with a message naming each wrong variable (`docker compose logs marten`); secret values are never printed.

### 5. Start

```sh
docker compose up -d
docker compose ps      # STATUS becomes "healthy"
```

Open `http://<server>:8000` (plus `BASE_PATH`, if set) and log in with your password.

### 6. Add scripts

Each script is a folder in `./scripts` with a `script.yaml`; see [docs/script-manifest.md](docs/script-manifest.md) and the [examples](examples/scripts/). Script secrets go into `./config/secrets.env` as `KEY=VALUE` lines and reach only the scripts that list them. Their values are masked in the run's log and events, and in the app log and `AppError` events while a run of the script is queued or running. Changes are picked up within a few seconds, without a restart.

### Upgrading

Change the image tag in `compose.yaml` to the new version (read the [changelog](CHANGELOG.md) first), then:

```sh
docker compose pull
docker compose up -d
```

The database is migrated automatically at startup. Back up `./data` before upgrading.

### Stopping and restarting

When the container stops (`docker compose stop`, `down`, `up -d` with a new image, or a host reboot), Marten closes open live-log views, marks active and queued runs `interrupted` and ends their scripts: SIGTERM to the run's process group, then SIGKILL 3 seconds later. A local run is usually stopped within a few seconds. Stopping a host run sends `kill` over SSH, which can take longer when the host is slow or unreachable (up to about 50 seconds in the worst case), so the example `compose.yaml` sets `stop_grace_period: 1m`; with `docker run`, pass `--stop-timeout 60`. With Docker's default of 10 seconds a slow stop is cut short by SIGKILL, and a host script may keep running on the host. A host command run as root through `sudo` that does not end on SIGTERM keeps running on the host (see [host-ssh-setup.md](docs/host-ssh-setup.md#stopping-a-host-run-and-losing-the-session)).

## Images

Images are published to the GitHub Container Registry for every version tag ([ADR 0009](docs/adr/0009-image-distribution.md)), starting with `0.1.0`; pre-releases (`beta`) start with 0.2.0. Every image is for `linux/amd64` only ([#36](https://github.com/DTroczyk/marten/issues/36) plans multi-arch images).

| Tag | Contents |
| --- | --- |
| `ghcr.io/dtroczyk/marten:beta` | newest pre-release; for testing, may break |
| `ghcr.io/dtroczyk/marten:latest` | newest stable release |
| `ghcr.io/dtroczyk/marten:<version>`, `:<major>.<minor>` | a specific version |

Version tags are `X.Y.Z` (e.g. `0.1.0`) and `X.Y` (e.g. `0.1`, the newest patch of that line); `X` follows from 1.0. If the package is private, log in to `ghcr.io` first ([step 1 of the installation](#1-get-the-image)).

From v1.0.0, stable releases are also published to Docker Hub.

## Documentation

- [docs/script-manifest.md](docs/script-manifest.md): every `script.yaml` field, with examples
- [docs/host-ssh-setup.md](docs/host-ssh-setup.md): running scripts on the Docker host over SSH
- [docs/event-sinks.md](docs/event-sinks.md): sending run events to Seq
- [docs/spec.md](docs/spec.md): the full specification

## Security

Marten executes arbitrary code by design. **Run it only on a trusted network (LAN or VPN) and never expose it directly to the internet.** It protects access with a login (or your reverse proxy's authentication), not by inspecting scripts. See [SECURITY.md](SECURITY.md) for reporting vulnerabilities.

## Development

The project is developed with AI assistance (Claude Code) under the maintainer's review: every change goes through an issue, a reviewed pull request and CI.

- [CLAUDE.md](CLAUDE.md): conventions, commands, Definition of Done
- [docs/spec.md](docs/spec.md): specification
- [docs/roadmap.md](docs/roadmap.md): milestones and issues
- [docs/adr/](docs/adr/): architecture decisions

Quick start for development (only Docker needed):

```sh
make dev            # app with reload on http://localhost:8000, Seq on http://localhost:5380
make check-docker   # lint, type check and tests in a container
make test-image     # the same checks in the image, plus image smoke tests
```

Contributions: see [CONTRIBUTING.md](CONTRIBUTING.md). Everyone taking part follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## License

[GNU Affero General Public License v3.0 only](LICENSE). If you run a modified version as a network service, you must offer its source to its users.
