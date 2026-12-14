"""Tests for unhandled request errors: a plain 500 and an AppError event."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from starlette.responses import StreamingResponse
from starlette.types import Message, Receive, Scope, Send

from marten.config import load_settings
from marten.events import lifecycle
from marten.events.model import EventType
from marten.events.sinks import SinkType
from marten.main import create_app
from marten.web.errors import UnhandledErrorMiddleware
from marten.web.security import public
from tests.event_fakes import FakeSink


@public
async def broken_route() -> None:
    raise RuntimeError("database password is hunter2-xyz")


@public
async def broken_stream() -> StreamingResponse:
    async def chunks() -> AsyncIterator[bytes]:
        yield b"partial"
        raise RuntimeError("stream broke")

    return StreamingResponse(chunks())


@pytest.fixture
def app_with_sink(
    env: pytest.MonkeyPatch, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[FastAPI, FakeSink]:
    sink = FakeSink("seq")
    fake_types = {"seq": SinkType(required_settings=(), create=lambda _settings: sink)}
    monkeypatch.setattr(lifecycle, "SINK_TYPES", fake_types)
    env.setenv("DATA_DIR", str(tmp_path))
    env.setenv("EVENT_SINKS", "seq")
    env.setenv("SEQ_URL", "http://seq:5341")
    app = create_app(load_settings())
    app.add_api_route("/boom", broken_route)
    app.add_api_route("/boom-stream", broken_stream)
    return app, sink


async def get(app: FastAPI, path: str) -> httpx.Response:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(path)


async def test_unhandled_error_returns_plain_500_and_emits_app_error(
    app_with_sink: tuple[FastAPI, FakeSink],
) -> None:
    app, sink = app_with_sink
    response = await get(app, "/boom?token=query-secret")
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    (event,) = sink.events
    assert event.type == EventType.APP_ERROR
    assert event.message_template == "Unhandled error in GET /boom"
    assert event.exception is not None
    assert "RuntimeError: database password is hunter2-xyz" in event.exception
    assert "query-secret" not in repr(event)


async def test_error_after_the_response_started_is_still_reported(
    app_with_sink: tuple[FastAPI, FakeSink],
) -> None:
    app, sink = app_with_sink
    with pytest.raises(RuntimeError, match="stream broke"):
        await get(app, "/boom-stream")
    (event,) = sink.events
    assert event.message_template == "Unhandled error in GET /boom-stream"


async def test_other_scopes_pass_through() -> None:
    seen: list[str] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> Message:
        return {"type": "lifespan.startup"}

    async def send(message: Message) -> None:
        return None

    await UnhandledErrorMiddleware(inner)({"type": "lifespan"}, receive, send)
    assert seen == ["lifespan"]
