"""Tests for the security headers: framing on every response, no-store on private pages."""

from pathlib import Path

import httpx
import pytest
from starlette.responses import HTMLResponse, PlainTextResponse
from starlette.types import Receive, Scope, Send

from marten.web.headers import SecurityHeadersMiddleware
from tests.integration.test_auth import PASSWORD_HASH, new_app, running, sign_in
from tests.integration.test_errors import broken_route


@pytest.fixture
def auth_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A valid environment with a real password hash and a temporary data directory."""
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("DATA_DIR", str(tmp_path))
    return env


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


async def test_head_and_form_expired_responses_forbid_framing(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        head = await client.head("/login")
        stale_token = await sign_in(client)
        client.cookies.clear()  # as if signed out, then signed in again in another tab
        await sign_in(client)
        expired = await client.post("/logout", data={"csrf_token": stale_token})
    assert expired.status_code == 403
    for response in (head, expired):
        assert_frame_headers(response)


async def test_unhandled_error_page_forbids_framing(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    app.add_api_route("/boom", broken_route)
    async with running(app) as client:
        response = await client.get("/boom")
    assert response.status_code == 500
    assert_frame_headers(response)


async def served_through_middleware(headers: dict[str, str]) -> httpx.Response:
    """A response with ``headers``, passed through the middleware."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        await PlainTextResponse("ok", headers=headers)(scope, receive, send)

    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(app))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get("/")


async def test_own_frame_headers_of_a_response_are_kept() -> None:
    response = await served_through_middleware(
        {"X-Frame-Options": "SAMEORIGIN", "Content-Security-Policy": "frame-ancestors 'self'"}
    )
    assert response.headers.get_list("x-frame-options") == ["SAMEORIGIN"]
    assert response.headers.get_list("content-security-policy") == ["frame-ancestors 'self'"]


async def test_a_policy_without_frame_ancestors_gets_one_more_policy() -> None:
    response = await served_through_middleware({"Content-Security-Policy": "sandbox"})
    assert response.headers.get_list("content-security-policy") == [
        "sandbox",
        "frame-ancestors 'none'",
    ]
    assert response.headers["x-frame-options"] == "DENY"


async def test_a_start_message_without_headers_gets_them() -> None:
    async def bare(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 204})
        await send({"type": "http.response.body", "body": b""})

    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(bare))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")
    assert_frame_headers(response)


@pytest.mark.parametrize("path", ["/", "/runs", "/partials/runs", "/runs/999999"])
async def test_signed_in_pages_are_not_stored(auth_env: pytest.MonkeyPatch, path: str) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        response = await client.get(path)
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"


async def test_form_expired_page_is_not_stored(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        stale_token = await sign_in(client)
        client.cookies.clear()  # as if signed out, then signed in again in another tab
        await sign_in(client)
        response = await client.post("/logout", data={"csrf_token": stale_token})
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["/login", "/health", "/static/app.css", "/no-such-page"])
async def test_public_responses_keep_their_caching(auth_env: pytest.MonkeyPatch, path: str) -> None:
    async with running(new_app()) as client:
        anonymous = await client.get(path)
        await sign_in(client)
        signed_in = await client.get(path, follow_redirects=False)
    for response in (anonymous, signed_in):
        assert response.headers.get("cache-control") != "no-store"


async def test_a_cache_control_set_by_the_response_is_kept() -> None:
    async def signed_in_page(scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})["identity"] = "owner"
        response = HTMLResponse("<p>ok</p>", headers={"Cache-Control": "private, max-age=5"})
        await response(scope, receive, send)

    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(signed_in_page))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")
    assert response.headers.get_list("cache-control") == ["private, max-age=5"]


async def test_non_html_responses_to_a_signed_in_user_are_not_changed() -> None:
    async def signed_in_text(scope: Scope, receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})["identity"] = "owner"
        await PlainTextResponse("ok")(scope, receive, send)

    transport = httpx.ASGITransport(app=SecurityHeadersMiddleware(signed_in_text))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/")
    assert "cache-control" not in response.headers


async def test_form_expired_page_of_the_language_switch_is_not_stored(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        stale_token = await sign_in(client)
        client.cookies.clear()  # as if signed out, then signed in again in another tab
        token = await sign_in(client)
        response = await client.post(
            "/language", data={"csrf_token": stale_token, "language": "pl", "next": "/"}
        )
    assert response.status_code == 403
    assert token in response.text
    assert response.headers["cache-control"] == "no-store"
