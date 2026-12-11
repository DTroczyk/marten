# 5. AGPL-3.0 license and DCO sign-off

Date: 2026-12-11

## Status

Accepted

## Context

Marten is open source and self-hosted. The maintainer wants improvements made by others, including those who run modified versions as a network service, to flow back to the community. Contributions must have a clear origin, and contributors should not need to sign a separate agreement.

## Decision

- License the project under **AGPL-3.0-only** (`LICENSE`, `pyproject.toml`).
- Require a **Developer Certificate of Origin** sign-off (`git commit -s`) on every commit instead of a CLA.
- Before v1.0, external pull requests are not accepted; issues and discussions are welcome (`CONTRIBUTING.md`).

## Consequences

- Anyone offering a modified Marten over a network must publish their changes.
- Some companies avoid AGPL software; this is accepted.
- Changing the license later would need the consent of all contributors, so it is treated as permanent and requires an ADR.
