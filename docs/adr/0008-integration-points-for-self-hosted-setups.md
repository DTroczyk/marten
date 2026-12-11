# 8. Integration points for common self-hosted setups

Date: 2026-12-11

## Status

Accepted

## Context

Self-hosters rarely start from a blank slate. They already run a reverse proxy, an identity provider, a notification channel, a secrets mechanism, a logging stack. A tool that assumes different choices is dismissed with "nice, but I use X". ADR 0007 handled this for central logging; the same question applies elsewhere.

Some of these choices are cheap now and expensive later, because they touch every template, the public `script.yaml` format or the container's security model. Others are features nobody needs yet; building them early would be wasted code.

## Decision

Adopt the integration points listed in spec §11, split in two groups.

**Built in v0.1–v0.2**, because retrofitting them is costly or they block common setups:

- **`BASE_PATH`** for serving under a subpath, and **`TRUSTED_PROXIES`** for honouring `X-Forwarded-*` only from known proxies. All app URLs go through `url_for` or a helper.
- **`<NAME>_FILE`** for every secret setting (Docker/Compose secrets).
- **`AUTH_MODE=proxy`** (M2): trust an identity header from `TRUSTED_PROXIES` for setups behind Authelia, Authentik or oauth2-proxy. Still one account; this is not multi-user support.
- **Named targets**: `run.target` is `local` or a host name; the `SSH_*` host is named `host`. The manifest format stays stable when more hosts arrive.
- **Notifications through Apprise** (M2) instead of ntfy only: one dependency covers Discord (the maintainer's choice and the documented example), Telegram, Slack, Gotify, ntfy, e-mail and many more via URLs in `NOTIFY_URLS`. `PUBLIC_URL` provides links for runs without a request context.
- **`PUID`/`PGID`** in the image: the entrypoint aligns the app user with the owner of mounted folders and drops privileges; the app never runs as root.

**Planned, backlog after v1.0** (milestone M4): OTLP and JSON-stdout event sinks, multiple named SSH hosts, `run.interpreter`, Prometheus metrics, MQTT / Home Assistant, more secret providers, PostgreSQL. For these, nothing is built now; instead the spec fixes constraints that keep each one a small additive change: hosts looked up by name, interpreter chosen in one function, script secrets behind a provider interface, no SQLite-specific SQL outside `db/`, run state flowing through the event dispatcher, and manifests rejecting unknown fields.

## Consequences

- New dependencies: `uvicorn` and `httpx` (dev) for M0-05; `apprise` in M2-07.
- New settings: `AUTH_MODE`, `AUTH_PROXY_HEADER`, `AUTH_PROXY_LOGOUT_URL`, `TRUSTED_PROXIES`, `BASE_PATH`, `PUBLIC_URL`, `NOTIFY_URLS` (replaces `NTFY_URL`), `PUID`, `PGID`, and `<NAME>_FILE` variants of secret settings.
- `APP_PASSWORD_HASH` is required only in password mode.
- The container starts as root briefly when `PUID`/`PGID` handling is used; the entrypoint is part of the security review (M3-02).
- Reverse proxy authentication widens the trust boundary to the proxy; misconfigured `TRUSTED_PROXIES` would allow header spoofing, so startup refuses proxy mode without it and tests cover spoofed headers.
- `run.target: host` keeps working unchanged when multiple hosts are added.
