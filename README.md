<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/assets/marten-logo-dark.png">
    <img src="docs/assets/marten-logo-light.png" alt="Marten" width="420">
  </picture>
</p>

<p align="center">
  <a href="https://github.com/DTroczyk/marten/actions/workflows/ci.yml"><img src="https://github.com/DTroczyk/marten/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-AGPL--3.0-blue" alt="License: AGPL-3.0"></a>
  <img src="https://img.shields.io/badge/status-pre--release-orange" alt="Status: pre-release">
</p>

**Marten** is a lightweight, self-hosted web panel for running your Python and shell scripts: by hand with parameters, on a cron schedule or once at a given time. Scripts run inside the container or on the Docker host over SSH. Every run keeps its log in the panel and can be reported to your central logging system (Seq first, more to come). It works well on a phone, speaks English and Polish, and fits into existing setups: reverse proxy subpaths, Docker secrets, `PUID`/`PGID`.

## Status

**Pre-release.** Marten is under active development towards v0.1.0 and not ready for use yet. Follow the [roadmap](docs/roadmap.md) and the [milestones](https://github.com/DTroczyk/marten/milestones).

## Images

Images are published to the GitHub Container Registry for every version tag ([ADR 0009](docs/adr/0009-image-distribution.md)). The first one will be `v0.1.0`; pre-releases (`beta`) start with 0.2.0.

| Tag | Contents |
| --- | --- |
| `ghcr.io/dtroczyk/marten:beta` | newest pre-release; for testing, may break |
| `ghcr.io/dtroczyk/marten:latest` | newest stable release |
| `ghcr.io/dtroczyk/marten:<version>`, `:<major>.<minor>` | a specific version |

```sh
docker pull ghcr.io/dtroczyk/marten:latest
```

From v1.0.0, stable releases are also published to Docker Hub.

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
