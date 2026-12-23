"""Tests for the Seq sink: CLEF payload, headers and error handling."""

import asyncio
import json
import logging
import socket
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest

from marten.config import load_settings
from marten.events.dispatcher import EventDispatcher
from marten.events.model import (
    Event,
    EventLevel,
    EventType,
    PropertyValue,
    app_error,
    login_failed,
    run_failed,
)
from marten.events.sinks import SINK_TYPES
from marten.events.sinks.base import SinkUnavailableError
from marten.events.sinks.seq import (
    MAX_STRING_LENGTH,
    SeqSink,
    _redirect_origin,
    create_seq_sink,
    request_bodies,
    to_clef,
)

API_KEY = "seq-api-key-for-tests"
WHEN = datetime(2026, 12, 11, 8, 30, 15, 123000, tzinfo=UTC)


def sink_with(handler: Callable[[httpx.Request], httpx.Response], **kwargs: str) -> SeqSink:
    return SeqSink(
        kwargs.get("url", "http://seq:5341/"),
        kwargs.get("api_key"),
        transport=httpx.MockTransport(handler),
    )


def recording(status: int = 201) -> tuple[list[httpx.Request], SeqSink, SeqSink]:
    """Requests seen and two sinks (with and without API key) answering ``status``."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    return requests, sink_with(handler, api_key=API_KEY), sink_with(handler)


def lines(request: httpx.Request) -> list[dict[str, PropertyValue]]:
    body = request.content.decode("utf-8")
    assert body.endswith("\n")
    return [json.loads(line) for line in body.splitlines()]


async def test_batch_is_posted_as_clef_lines_with_api_key() -> None:
    requests, sink, _ = recording()
    failed = run_failed(
        script="backup",
        run_id=7,
        trigger="cron",
        target="host",
        exit_code=3,
        duration_ms=1500,
        timestamp=WHEN,
    )
    await sink.send([failed, login_failed("203.0.113.5", timestamp=WHEN)])
    await sink.aclose()

    (request,) = requests
    assert request.method == "POST"
    assert str(request.url) == "http://seq:5341/api/events/raw?clef"
    assert request.headers["Content-Type"] == "application/vnd.serilog.clef"
    assert request.headers["X-Seq-ApiKey"] == API_KEY
    first, second = lines(request)
    assert first == {
        "@t": "2026-12-11T08:30:15.123000Z",
        "@mt": "Run {RunId} of {Script} failed with exit code {ExitCode} after {DurationMs} ms",
        "@l": "Error",
        "EventType": "RunFailed",
        "Application": "Marten",
        "Script": "backup",
        "RunId": 7,
        "Trigger": "cron",
        "Target": "host",
        "ExitCode": 3,
        "DurationMs": 1500,
    }
    assert second["@mt"] == "Failed login from {ClientIp}"
    assert second["@l"] == "Warning"
    assert second["ClientIp"] == "203.0.113.5"
    assert second["Target"] is None


async def test_api_key_header_is_absent_without_key() -> None:
    requests, _, sink = recording()
    await sink.send([login_failed("::1")])
    await sink.aclose()
    assert "X-Seq-ApiKey" not in requests[0].headers


async def test_empty_batch_sends_nothing() -> None:
    requests, sink, _ = recording()
    await sink.send([])
    await sink.aclose()
    assert requests == []


def test_exception_and_at_properties_in_clef() -> None:
    event = app_error(
        "Boom", "Traceback (most recent call last):\nValueError: boom", timestamp=WHEN
    )
    clef = to_clef(event)
    assert clef["@x"] == "Traceback (most recent call last):\nValueError: boom"
    assert clef["@mt"] == "Boom"
    odd = Event(event.type, event.level, "x", {"@odd": 1}, WHEN)
    assert to_clef(odd)["@@odd"] == 1


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 503])
async def test_unavailable_seq_raises_for_retry(status: int) -> None:
    _, sink, _ = recording(status)
    with pytest.raises(SinkUnavailableError, match=str(status)):
        await sink.send([login_failed("::1")])
    await sink.aclose()


@pytest.mark.parametrize("status", [400, 413, 422])
async def test_rejected_batch_is_dropped_and_logged_without_key(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    _, sink, _ = recording(status)
    with caplog.at_level(logging.ERROR, logger="marten.events"):
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert f"Seq rejected 1 event(s), last with HTTP {status}; dropped them" in caplog.text
    assert API_KEY not in caplog.text


async def test_connection_refused_raises() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    sink = SeqSink(f"http://127.0.0.1:{port}")
    with pytest.raises(SinkUnavailableError, match="cannot reach Seq"):
        await sink.send([login_failed("::1")])
    await sink.aclose()


@asynccontextmanager
async def fake_seq(received: list[bytes], status_line: bytes) -> AsyncIterator[int]:
    """A minimal HTTP server answering every request with ``status_line``."""

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            int(line.split(b":", 1)[1])
            for line in head.split(b"\r\n")
            if line.lower().startswith(b"content-length:")
        )
        received.append(head + await reader.readexactly(length))
        writer.write(b"HTTP/1.1 " + status_line + b"\r\nContent-Length: 0\r\n\r\n")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    async with server:
        yield server.sockets[0].getsockname()[1]


async def test_sink_against_a_real_http_server() -> None:
    received: list[bytes] = []
    async with fake_seq(received, b"201 Created") as port:
        sink = SeqSink(f"http://127.0.0.1:{port}", API_KEY)
        await sink.send([login_failed("::1", timestamp=WHEN)])
        await sink.aclose()

    (raw,) = received
    head, _, body = raw.partition(b"\r\n\r\n")
    assert head.startswith(b"POST /api/events/raw?clef HTTP/1.1")
    assert b"x-seq-apikey: " + API_KEY.encode() in head.lower()
    assert json.loads(body)["EventType"] == "LoginFailed"


def test_seq_is_registered_and_built_from_settings(env: pytest.MonkeyPatch) -> None:
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    env.setenv("SEQ_API_KEY", API_KEY)
    settings = load_settings()
    assert SINK_TYPES["seq"].required_settings == ("seq_url",)
    sink = SINK_TYPES["seq"].create(settings)
    assert isinstance(sink, SeqSink)
    assert sink.name == "seq"


def test_seq_sink_needs_url(env: pytest.MonkeyPatch) -> None:
    with pytest.raises(ValueError, match="SEQ_URL"):
        create_seq_sink(load_settings())


async def test_rejections_are_logged_at_most_once_a_minute(
    caplog: pytest.LogCaptureFixture,
) -> None:
    _, sink, _ = recording(400)
    with caplog.at_level(logging.ERROR, logger="marten.events"):
        for _ in range(3):
            await sink.send([login_failed("::1")])
    await sink.aclose()
    assert len([r for r in caplog.records if "rejected" in r.getMessage()]) == 1


async def test_lone_surrogates_are_sent_escaped() -> None:
    requests, sink, _ = recording()
    name = b"report-\xff.txt".decode("utf-8", "surrogateescape")
    failure = app_error(f"cannot open {name}", f"FileNotFoundError: {name}", timestamp=WHEN)
    await sink.send([failure])
    await sink.aclose()
    (line,) = lines(requests[0])
    assert line["@mt"] == "cannot open report-\\udcff.txt"
    assert line["@x"] == "FileNotFoundError: report-\\udcff.txt"


def test_very_long_strings_are_truncated() -> None:
    long_line = "x" * (MAX_STRING_LENGTH + 10)
    event = Event(EventType.RUN_OUTPUT, EventLevel.INFORMATION, "{Line}", {"Line": long_line}, WHEN)
    value = to_clef(event)["Line"]
    assert isinstance(value, str)
    assert value == "x" * MAX_STRING_LENGTH + "... [truncated 10 characters]"


def test_large_batches_are_split_by_size() -> None:
    batch = [login_failed(f"10.0.0.{n}", timestamp=WHEN) for n in range(10)]
    line_size = len(request_bodies(batch[:1]).__next__())
    bodies = list(request_bodies(batch, max_bytes=line_size * 4))
    assert [body.count(b"\n") for body in bodies] == [4, 4, 2]
    assert all(len(body) <= line_size * 4 for body in bodies)
    oversized = list(request_bodies(batch[:2], max_bytes=10))
    assert [body.count(b"\n") for body in oversized] == [1, 1]


async def test_sink_posts_one_request_per_body() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(201)

    sink = SeqSink("http://seq", transport=httpx.MockTransport(handler), max_request_bytes=10)
    await sink.send([login_failed("::1"), login_failed("::2")])
    await sink.aclose()
    assert [len(lines(request)) for request in requests] == [1, 1]


@pytest.mark.parametrize("status", [200, 201, 202, 204])
async def test_any_2xx_counts_as_delivered(status: int, caplog: pytest.LogCaptureFixture) -> None:
    _, sink, _ = recording(status)
    with caplog.at_level(logging.DEBUG, logger="marten.events"):
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert [r for r in caplog.records if r.name.startswith("marten")] == []


def redirecting(status: int, location: str | None) -> tuple[list[httpx.Request], SeqSink]:
    """Requests seen and a sink (with API key) whose Seq answers a redirect to ``location``."""
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        headers = {"Location": location} if location is not None else {}
        return httpx.Response(status, headers=headers)

    return requests, sink_with(handler, api_key=API_KEY)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_redirect_is_not_delivered_and_names_the_target(status: int) -> None:
    requests, sink = redirecting(status, "https://user:pw@seq.example:8443/api/events/raw?clef")
    with pytest.raises(SinkUnavailableError) as raised:
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert len(requests) == 1
    assert str(raised.value) == (
        f"Seq answered HTTP {status} redirecting to https://seq.example:8443; "
        "check SEQ_URL (redirects are not followed)"
    )


async def test_relative_redirect_names_the_configured_origin() -> None:
    _, sink = redirecting(301, "/elsewhere")
    with pytest.raises(SinkUnavailableError, match="redirecting to http://seq:5341; check"):
        await sink.send([login_failed("::1")])
    await sink.aclose()


@pytest.mark.parametrize("location", [None, ""])
async def test_redirect_without_usable_location_still_points_at_seq_url(
    location: str | None,
) -> None:
    _, sink = redirecting(302, location)
    with pytest.raises(SinkUnavailableError) as raised:
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert str(raised.value) == "Seq answered HTTP 302; check SEQ_URL (redirects are not followed)"


@pytest.mark.parametrize("status", [100, 103, 600])
async def test_unexpected_status_is_not_delivered(status: int) -> None:
    _, sink, _ = recording(status)
    with pytest.raises(SinkUnavailableError) as raised:
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert str(raised.value) == f"Seq answered HTTP {status}"


async def test_redirect_is_not_followed_by_a_real_client() -> None:
    received: list[bytes] = []
    status_line = b"301 Moved Permanently\r\nLocation: https://seq.example/api/events/raw?clef"
    async with fake_seq(received, status_line) as port:
        sink = SeqSink(f"http://127.0.0.1:{port}", API_KEY)
        try:
            with pytest.raises(
                SinkUnavailableError, match=r"301 redirecting to https://seq\.example"
            ):
                await sink.send([login_failed("::1")])
        finally:
            await sink.aclose()
    assert len(received) == 1


async def test_redirected_events_stay_buffered_until_seq_url_is_fixed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    answers = [301, 301, 201]
    delivered: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = answers.pop(0) if len(answers) > 1 else answers[0]
        if status == 201:
            delivered.append(request)
        return httpx.Response(status, headers={"Location": "https://seq.example/"})

    sink = sink_with(handler, api_key=API_KEY)
    dispatcher = EventDispatcher([sink], interval=0.01, max_backoff=0.02, close_timeout=0.5)
    with caplog.at_level(logging.WARNING, logger="marten.events"):
        dispatcher.start()
        dispatcher.emit(login_failed("::1"))
        for _ in range(400):
            if delivered:
                break
            await asyncio.sleep(0.005)
        await dispatcher.aclose()
    (request,) = delivered
    assert len(lines(request)) == 1
    warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert warnings == [
        "Event sink seq unavailable (Seq answered HTTP 301 redirecting to https://seq.example; "
        "check SEQ_URL (redirects are not followed)); retrying with backoff"
    ]
    assert API_KEY not in caplog.text


@pytest.mark.parametrize(
    ("location", "error"),
    [
        ("mailto:ops@example.com", "InvalidURL"),
        ("https://xn--n3h.example/", "InvalidCodepoint"),
        ("http://user:pw@[::1", "RemoteProtocolError"),
        ("http://user:pw@seq.example:port/", "RemoteProtocolError"),
    ],
)
async def test_malformed_redirect_location_is_retried_without_details(
    location: str, error: str
) -> None:
    _, sink = redirecting(302, location)
    with pytest.raises(SinkUnavailableError) as raised:
        await sink.send([login_failed("::1")])
    await sink.aclose()
    assert str(raised.value) == (
        f"Seq answered a redirect to an invalid URL; check SEQ_URL ({error})"
    )


@pytest.mark.parametrize(
    ("location", "origin"),
    [
        ("http://[::1]:8443/x", "http://[::1]:8443"),
        ("https://[2001:db8::5]/", "https://[2001:db8::5]"),
        ("https://u:p@/path", None),
        ("https:/relative", None),
    ],
)
async def test_redirect_target_is_formatted_for_the_log(location: str, origin: str | None) -> None:
    _, sink = redirecting(301, location)
    with pytest.raises(SinkUnavailableError) as raised:
        await sink.send([login_failed("::1")])
    await sink.aclose()
    target = f" redirecting to {origin}" if origin else ""
    assert str(raised.value) == (
        f"Seq answered HTTP 301{target}; check SEQ_URL (redirects are not followed)"
    )


@pytest.mark.parametrize(
    ("location", "origin"),
    [("http://[::1", None), ("https://xn--n3h.example/", "https://xn--n3h.example")],
)
def test_redirect_origin_is_defensive(location: str, origin: str | None) -> None:
    request = httpx.Request("POST", "http://seq:5341/api/events/raw?clef")
    response = httpx.Response(301, headers={"Location": location}, request=request)
    assert _redirect_origin(response) == origin
