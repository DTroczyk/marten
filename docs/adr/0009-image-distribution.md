# 9. Container image distribution

Date: 2026-12-11

## Status

Accepted

## Context

Marten is installed as a container image. The maintainer wants to test pre-release versions on their own server by pulling an image, but only once a version is worth deploying, not for every merge. Other users will expect an image in a well-known registry once the project reaches 1.0.

Two registries matter:

- **GitHub Container Registry (GHCR)**: next to the code, uses the workflow's `GITHUB_TOKEN`, no extra account or secret, free for public images.
- **Docker Hub**: the default registry of the Docker CLI and of most self-hosting guides and templates (e.g. Unraid), so the place many users look first. It needs a separate account and an access token.

Private GHCR images were considered for pre-releases and rejected: the source is public anyway, every host pulling the image would need a personal access token, and private storage on the free plan is limited (500 MB), which a few image versions already fill.

## Decision

- **Images are built only from version tags**, never from every push to `main`. A tag is created deliberately when a version is ready to be deployed.
- **GHCR gets every version, before and after 1.0:**
  - pre-release tags (`vX.Y.Z-beta.N`, `-rc.N`) publish their exact version and the moving tag `beta` (the newest pre-release);
  - stable tags publish `X.Y.Z`, `X.Y`, `X` (from 1.0) and `latest`.
- **Docker Hub gets stable releases only, from `v1.0.0` on**: `X.Y.Z`, `X.Y`, `X` and `latest`. No pre-releases, no `beta`.
- The Docker Hub image is copied from GHCR by digest, not rebuilt, so both registries serve identical, equally signed images.
- Images are built once in CI after the test stage and the image smoke tests pass. They carry OCI labels, provenance and an SBOM attestation. Signing with cosign and multi-arch builds follow in M3-03.

## Consequences

- The first image is `v0.1.0`, the first version the maintainer deploys on their server. Pre-releases with the `beta` tag start with the 0.2.0 cycle. Until `v0.1.0`, development builds are tested locally with `make dev` or `make image`.
- `beta` can lag behind `latest` after a stable release; users who want stability use `latest` or a version tag.
- From 1.0, the release workflow needs Docker Hub credentials as repository secrets: an access token, not the password.

## Amendment (2026-12-17): package visibility

The context above rejected private GHCR images as a plan. In practice, a new GHCR package is private by default, and the maintainer's server can already pull private packages with a `read:packages` token. Making the `marten` package public is therefore **optional**, not a release step:

- the release workflow publishes the same tags whether the package is public or private;
- while it is private, every host that pulls it logs in once with `docker login ghcr.io` and a personal access token (classic) with only `read:packages`, as the README describes;
- the maintainer may make it public in the package settings at any time; this needs no change in the repository.

While the package is private, its storage may count against the account's Packages quota if GitHub bills the Container registry; prune old versions if needed.
