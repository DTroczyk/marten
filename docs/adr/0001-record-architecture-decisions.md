# 1. Record architecture decisions

Date: 2026-12-11

## Status

Accepted

## Context

Marten is run like a commercial product with a single maintainer and AI-assisted development. Decisions made in conversations or in pull request threads get lost, and an assistant starting a fresh session has no memory of why things are the way they are. Public contracts (the `script.yaml` format, event names and properties, environment variables passed to scripts) must not change by accident.

## Decision

Record architecturally significant decisions as Architecture Decision Records in `docs/adr/`, following Michael Nygard's format: title, date, status, context, decision, consequences.

- Files are named `NNNN-short-title.md` with a four-digit, increasing number.
- An ADR is written in the same pull request as the change it describes, or before it.
- Accepted ADRs are not rewritten. A changed decision gets a new ADR that supersedes the old one; the old one's status becomes "Superseded by N".
- Changes to the public contracts, the license or the event names always need an ADR (`CLAUDE.md`).

## Consequences

- Reviewers and future sessions can find the reasoning behind a choice in one place.
- Writing an ADR adds a small cost to significant changes; trivial changes do not need one.
