# 11. Stop runs from the panel

Date: 2026-12-23

## Status

Proposed

## Context

A running run can end early only through its `timeout` or by stopping the whole app (spec §3). A stuck run, or one started with the wrong parameters (e.g. a long backup), keeps going until the timeout, or the owner restarts the container, which interrupts every other active run too. A queued run cannot be taken out of the queue at all. Issue #127 asks for a "Stop" action in the panel.

Stopping needs a way to record and report what happened. The existing outcomes do not fit:

- `failed` / `RunFailed` and `timed_out` / `RunTimedOut` describe the script or its limits, not a decision of the owner. Notifications (M2-07, spec §11) are sent for them, and a stopped run should not page anyone.
- `interrupted` means "the app stopped or crashed while the run was active". It is set without an event, also at the next start after a crash. Reusing it for a deliberate stop would blur both meanings in the run history and in filters.

Run statuses are stored with a CHECK constraint, and event names, levels and properties are a public contract (spec §5, CLAUDE.md). Both changes need this ADR.

## Decision

1. **A new run status `stopped`**: the owner stopped the run, or removed it from the queue, before it ended. It is a final status, like `succeeded` or `timed_out`. The database gets it through an Alembic migration that rewrites the CHECK constraint of `runs.status`; the downgrade turns `stopped` runs into `interrupted` before restoring the old constraint.
2. **A new event `RunStopped`**, level Warning, message template `Run {RunId} of {Script} stopped after {DurationMs} ms`, with the common properties plus `DurationMs`, like `RunTimedOut` (the exit status is recorded on the run, not in the event). A queued run that is stopped emits `RunStopped` without `RunStarted`, with `DurationMs` 0 (as a queued run that fails to start emits `RunFailed` without `RunStarted`, spec §3).
3. **Stopping a running run uses the timeout path**: SIGTERM to the run's process group, SIGKILL after the same grace period as a timeout (10 s); for a host run, `kill` over a second channel of the same SSH connection, followed by the check from #128 that warns when the group could not be stopped. The run log gets the line `marten: stopped from the panel` before the signals are sent. The exit status is recorded as for a timed-out run (the status the command reported, else the negative number of the last signal sent).
4. **Stopping a queued run** takes it out of the queue: it never starts, gets `stopped` with no `started_at`, and the next queued run of the script keeps its place in the order.
5. **Races**: the stop only applies to an unfinished run. If the run ends on its own while the stop is in progress, the real result is kept and no `RunStopped` is emitted. A second stop request for a run that is already being stopped changes nothing. During app shutdown, stop requests are refused; the run ends as `interrupted` as before.
6. **Interface**: a "Stop" button on the run page and on the script page while a run is `running` or `queued`, sent as a CSRF-protected `POST` to a run-scoped route, with a confirmation through the `hx-confirm` attribute (no inline JavaScript). The live log shows the end of the run as for any other end. A webhook or API to stop runs is not part of this decision.
7. **Notifications and retention**: `stopped` runs do not trigger notifications (they are not failures) and are kept and deleted by `keep_runs` like any other finished run. In the UI, `stopped` gets its own status badge and filter value.
8. **No owner identity is recorded**: Marten has one user (spec §1, non-goals), so "stopped from the panel" says who stopped the run.

## Consequences

- Consumers of events (Seq queries, dashboards, alerts) see a new event type `RunStopped`; nothing existing changes meaning. A consumer that treats every unknown event as an error should treat it as a warning instead.
- `RunStatus` gets a member, the run filters and status badges a value, and both catalogs new strings.
- The runner needs a stop request per active run that ends the executor through the timeout path instead of the shutdown path; the shutdown path (SIGKILL after 3 s, status `interrupted`) is unchanged.
- The same limit as for timeouts applies to host commands run through `sudo` (#128): processes the SSH user may not signal can survive SIGKILL, and the run log then says the command may still be running.
- Spec §3 (lifecycle and statuses), §5 (events table), §8 (UI) and §11 (notifications) are updated in the pull request that implements this ADR, which also changes the status of this ADR to Accepted.
