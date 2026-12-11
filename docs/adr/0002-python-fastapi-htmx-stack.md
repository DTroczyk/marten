# 2. Python, FastAPI and htmx

Date: 2026-12-11

## Status

Accepted

## Context

Marten runs scripts, streams their output and offers a small, mobile-friendly UI. It is developed by one maintainer with AI assistance and must stay light enough to run on a home server or a Raspberry Pi. Most managed scripts are Python, and Python dependencies of scripts are handled by `uv`.

Requirements on the stack:

- first-class async I/O for subprocesses, SSH and HTTP (Seq), without blocking;
- server-rendered pages that work on a phone, with live log updates;
- no JavaScript build toolchain to maintain;
- strong typing and fast feedback in CI.

Alternatives considered: Go (single binary, but a second language next to the Python scripts and a slower UI iteration loop), Node with a SPA framework (build step, larger surface), Django (heavier, sync-first).

## Decision

- **Python 3.12+**, packaged with **uv** (`pyproject.toml` + `uv.lock`).
- **FastAPI** with **Jinja2** templates; **htmx** for partial updates and **Server-Sent Events** for live logs; **Pico.css** for minimal styling. No JS build step; no inline JavaScript beyond small htmx glue.
- **pydantic-settings** for configuration and **Pydantic v2** for `script.yaml`.
- **asyncssh** for SSH, **croniter** with an own asyncio loop for scheduling (no APScheduler: one loop we fully control, aware of timezones and restarts).
- **ruff**, **mypy --strict**, **pytest** with pytest-asyncio and coverage; Playwright for end-to-end tests later.

## Consequences

- One language for the app, its tooling and most user scripts.
- The UI stays simple; rich client-side interactions are out of scope.
- New dependencies outside this list need the maintainer's approval (`CLAUDE.md`).
