<!-- Title in Conventional Commits style, e.g. feat(runner): stream SSH output as events -->

## What

<!-- What changed, briefly. -->

## Why

<!-- The problem this solves; link the spec section or ADR when relevant. -->

## How it was tested

<!-- Commands run and what you checked by hand. -->

## Review closely

<!-- Anything risky or uncertain. Remove if nothing. -->

## Definition of Done

- [ ] Code and tests are written; `make check` passes.
- [ ] Database changes come with an Alembic migration that upgrades and downgrades.
- [ ] Behaviour changes are reflected in `docs/` and example `script.yaml` files.
- [ ] New or changed UI strings are extracted and translated in every catalog (`make i18n`); no empty or fuzzy entries.
- [ ] The change was exercised in `compose.dev.yaml` (say how).
- [ ] Changes in `auth`, `runner`, `ssh` or secret handling are flagged for a separate security review.

Closes #
