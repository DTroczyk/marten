"""Tests for the security headers every response carries."""

from pathlib import Path

import httpx
import pytest
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from marten.web.headers import FRAME_HEADERS, SecurityHeadersMiddleware
from marten.web.security import public
from tests.integration.test_auth import PASSWORD_HASH, new_app, running, sign_in


@pytest.fixture
def auth_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A valid environment with a real password hash and a temporary data directory."""
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("DATA_DIR", str(tmp_path))
    return env


@public
async def broken_route() -> None:
    raise RuntimeError("boom")


def assert_frame_headers(response: httpx.Response) -> None:
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


@pytest.mark.parametrize(
    "path", ["/login", "/health", "/static/app.css", "/favicon.ico", "/", "/no-such-page"]
)
async def test_anonymous_responses_forbid_framing(auth_env: pytest.MonkeyPatch, path: str) -> None:
    async with running(new_app()) as client:
        response = await client.get(path)
    assert_frame_headers(response)


@pytest.mark.parametrize("path", ["/", "/runs", "/no-such-page"])
async def test_signed_in_pages_forbid_framing(auth_env: pytest.MonkeyPatch, path: str) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        response = await client.get(path)
    assert_frame_headers(response)


async def test_unhandled_error_page_forbids_framing(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    app.add_api_route("/boom", broken_route)
    async with running(app) as client:
        response = await client.get("/boom")
    assert response.status_code == 500
    assert_frame_headers(response)


async def test_a_header_set_by_the_response_is_kept() -> None:
    async def own_policy(scope: Scope, receive: Receive, send: Send) -> None:
        response = PlainTextResponse(
            "ok", headers={"Content-Security-Policy": "frame-ancestors 'self'"}
        )
        await response(scope, receive, send)

    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(own_policy))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")
    assert response.headers.get_list("content-security-policy") == ["frame-ancestors 'self'"]
    assert response.headers["x-frame-options"] == dict(FRAME_HEADERS)["X-Frame-Options"]
