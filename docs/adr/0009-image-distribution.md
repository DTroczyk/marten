# 9. Container image distribution

Date: 2026-12-11

## Status

Accepted

## Context

Marten is installed as a container image. The maintainer tests every merged change on their own server by pulling the image, and other users will expect an image in a well-known registry once the project is public at 1.0.

Two registries matter:

- **GitHub Container Registry (GHCR)**: next to the code, uses the workflow's `GITHUB_TOKEN`, no extra account or secret, free for public images.
- **Docker Hub**: the default registry of the Docker CLI and of most self-hosting guides and templates (e.g. Unraid), so the place many users look first. It needs a separate account and an access token.

Publishing every development build to Docker Hub would push unstable images to users who expect stability there.

## Decision

- **GHCR gets every build, before and after 1.0.** Every push to `main` publishes `edge` and `sha-<short>`; every version tag publishes its version tags. `latest` points to the newest stable (non-pre-release) version.
- **Docker Hub gets stable releases only, from `v1.0.0` on**: `X.Y.Z`, `X.Y`, `X` and `latest`. No `edge`, no `sha-*`, no pre-releases.
- The Docker Hub image is copied from GHCR by digest, not rebuilt, so both registries serve identical, equally signed images.
- Images are built once in CI after the test stage and the image smoke tests pass; they carry OCI labels, provenance and an SBOM attestation. Signing with cosign and multi-arch builds follow in M3-03.

## Consequences

- The maintainer can deploy `ghcr.io/dtroczyk/marten:edge` to test any merged change, from early M1 on.
- Before 1.0, `latest` on GHCR moves only with version tags (`v0.x.y`), never with `main`.
- From 1.0, the release workflow needs Docker Hub credentials as repository secrets (an access token, not the password).
- Users who want the newest features use GHCR; users who want stability can use either registry.
