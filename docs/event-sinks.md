# Event sinks

Marten emits its own events for runs and for the app itself (run started, output lines, finished, failed, timed out, stopped, skipped, app errors, failed logins). **Event sinks** deliver these events to a central logging system. Central logging is optional: with `EVENT_SINKS` empty (the default) no events leave the app, and the per-run logs in the panel work the same either way.

The event names, levels, message templates and properties are a public contract, described in [spec §5](spec.md#5-logs-and-event-sinks). Changing them needs an ADR. The design is in [ADR 0007](adr/0007-pluggable-event-sinks.md).

## Choosing sinks

`EVENT_SINKS` is a comma-separated list of sink names, for example `EVENT_SINKS=seq`. Several sinks can be listed to send every event to more than one system (for example while migrating). An unknown name, or a listed sink with a required setting missing, stops the app at startup with an error that names the setting.

## Available sinks

### `seq`

Sends events to [Seq](https://datalust.co/seq) in the Compact Log Event Format (CLEF).

| Variable | Required | Notes |
| --- | --- | --- |
| `SEQ_URL` | yes | address of the Seq ingestion endpoint, e.g. `http://seq:5341` |
| `SEQ_API_KEY` | no | sent as the `X-Seq-ApiKey` header; can be given as `SEQ_API_KEY_FILE` |

- Batches are posted to `{SEQ_URL}/api/events/raw?clef` with `Content-Type: application/vnd.serilog.clef`, one JSON object per line.
- Each event maps to `@t` (UTC timestamp), `@mt` (message template), `@l` (level), `@x` (exception, `AppError` only), `EventType`, and every property as a top-level field. A property not applicable to an event (for example `Script` on `LoginFailed`) is `null`.
- `AppError` uses the app log message as its template, with `{` and `}` escaped, and carries the stack trace in `@x`.
- Only a 2xx answer counts as delivered. When Seq is unreachable or answers a redirect (3xx), HTTP 401, 403, 404, 429, a 5xx status or any other unexpected status, the batch is kept and retried (redirects and 401/403/404 usually mean a wrong `SEQ_URL` or API key, which can be fixed without losing events); the failure and the recovery are each logged once. Redirects are never followed, so events and the API key are not re-sent to an address nobody configured; the log line names the status and where the redirect points (scheme, host and port only), e.g. when a proxy redirects `http://` to `https://`, set `SEQ_URL` to the final address. Any other 4xx answer (for example 400 or 413) drops the batch, because retrying would not help; such drops are logged with the status code at most once a minute, with a count.
- A request body is at most 1 MB; larger batches are split into several requests. If a later request of a batch fails, the batch is retried whole, so a few events may arrive twice. String values longer than 64 KB are cut and marked `... [truncated N characters]`, and characters that cannot be encoded as UTF-8 (such as undecodable file names) are sent as `\udcxx` escapes.

`compose.dev.yaml` starts a local Seq: events show up at http://localhost:5380.

## How delivery works

Every sink gets the same treatment from the dispatcher (`marten.events.dispatcher`):

- Secret values are masked before events are built, and the dispatcher masks the app's own secret settings again as a safety net. Values shorter than 4 characters are not masked; a warning names the secret, never its value. Each URL in `NOTIFY_URLS` is masked on its own too. A secret containing `{` or `}` is also masked in its escaped form inside message templates.
- Each sink has its own buffer of up to 10,000 events and about 64 MiB of event text (message, string properties and stack trace, counted in characters, plus 256 per event; output lines can be up to 1 MiB, so the count alone would not bound memory). When either limit is reached the oldest events are dropped; the number of dropped events is written to the app log at most once a minute and at shutdown.
- Every second the sink's task sends the buffered events in batches of up to 500 events and about 4 MiB (counted like the buffer; a single larger event is sent on its own). While a sink fails, it holds roughly 64 MiB of buffered events plus the batch being sent. These are estimates, not hard bounds: the newest event is always kept, stack traces are not cut, and non-ASCII text counts one per character.
- If a sink reports its target unavailable, the batch is kept and retried after a delay that doubles up to 30 seconds. Any other error while sending drops that batch (sending the same events again would fail the same way); such drops are logged at most once a minute, with a count. A slow or failing sink never delays the other sinks, runs or requests.
- At shutdown the buffers are flushed for up to 5 seconds; events still not delivered are counted in the app log.
- Errors logged by the app with an exception become `AppError` events, including unhandled exceptions in requests (the client gets a plain 500 without details). Their message and stack trace are masked with the app's secret settings and with the script secrets of every queued or running run, since an error raised while a run is prepared or executed may quote them; the app log on stderr is masked the same way. Errors from the event system itself are only written to the app log, so a broken sink cannot feed itself.

## Adding a sink

1. Add a module under `src/marten/events/sinks/`, e.g. `loki.py`, with a class that implements the `Sink` protocol from `marten.events.sinks.base`:
   - a `name` attribute (the name used in `EVENT_SINKS`);
   - `async send(batch)`: convert the events to the target's format and send them. Raise `SinkUnavailableError` (from the same module) when the batch should be retried because the target is unavailable; return normally when it was delivered or rejected for good (log the rejection without secrets, throttled). Any other exception drops the batch. Exception messages go to the app log, so they must not contain secrets;
   - `async aclose()`: release connections.

   Use the async API of the client library, never block the event loop, and never put secret values (API keys, tokens) into log messages or exceptions. Import `marten.config.Settings` only under `TYPE_CHECKING`: the settings module validates `EVENT_SINKS` against the registry, so a runtime import would be circular.
2. Add a factory function `create_<name>_sink(settings) -> Sink` in the module.
3. Add the sink's settings to `marten.config.Settings` with their own prefix (e.g. `LOKI_URL`, `LOKI_TOKEN`). Add secret settings to `SECRET_FIELDS` so they can come from `<NAME>_FILE` and are masked.
4. Register it in `SINK_TYPES` in `src/marten/events/sinks/__init__.py`, listing the settings that must be set when the sink is enabled:

   ```python
   "loki": SinkType(required_settings=("loki_url",), create=loki.create_loki_sink),
   ```

5. Write tests: the payload format, the authentication headers, retry on unavailability and the drop on permanent rejection (see `tests/unit/test_seq_sink.py`).
6. Document the sink and its settings in this file and in spec §6.

No other code changes: the dispatcher, the masking and the event contract are shared by all sinks.
