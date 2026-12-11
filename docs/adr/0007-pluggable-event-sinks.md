# 7. Pluggable event sinks

Date: 2026-12-11

## Status

Accepted

## Context

The first version of the spec sent every run event to Seq. The maintainer uses Seq, but potential users run other central logging systems (Grafana Loki, Elastic, an OpenTelemetry collector, Graylog, ...) or none at all. A panel hard-wired to one product loses those users ("nice, but I use X").

Constraints:

- Central logging must stay optional; the local per-run logs in the panel are always available.
- Behaviour that every target needs (secret masking, batching, buffering while the target is down, retries, never failing a run) should be written once.
- v0.1 should not grow in scope: only one target is needed now.

Options considered:

1. **Seq only**, others maybe later. Cheapest now, but the event format and the Seq client would leak into the core and every later target would mean refactoring.
2. **OpenTelemetry only** (OTLP logs). One protocol reaches many backends, but Seq's OTLP ingestion has limits, the maintainer's main target gets a second-class path, and an OTel collector becomes a requirement for simple setups.
3. **Own sink-independent events plus a small sink interface**, with Seq as the first implementation. A little more structure now; new targets are additive.

## Decision

Option 3.

- The app emits its own events (names, levels, message templates, properties as in spec §5). These are the public contract; changing them needs an ADR.
- A dispatcher masks secrets, batches, buffers per sink (bounded, oldest dropped first, counted), retries, and isolates sinks from each other and from runs.
- A sink implements one interface: take a batch of events, convert, send. Sinks live in `events/sinks/`, are registered by name, and own their settings under their own prefix (`SEQ_*`).
- `EVENT_SINKS` is a comma-separated list, empty by default. A list costs no more than a single value and allows sending to two systems at once, e.g. while migrating.
- Core code never imports a specific sink.
- Sinks are in-tree only; there is no third-party plugin mechanism (entry points) until there is a real need.

## Consequences

- v0.1 ships only `seq`. Candidates for later: `otlp` (OpenTelemetry, reaching Loki, Elastic and others through a collector) and `json-stdout` (for Docker log drivers).
- The event table in the spec is now product-neutral; Seq specifics (CLEF, `X-Seq-ApiKey`) are documented under the Seq sink.
- Module `seq/` is renamed to `events/`; label `area: seq` to `area: events`.
- Unknown sinks or a listed sink with missing settings fail startup instead of silently dropping events.
