"""Tests for login, sessions, CSRF, rate limiting and route protection through the app."""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.routing import APIRoute, iter_route_contexts
from sqlalchemy import select
from starlette.routing import Mount

from marten.auth import passwords
from marten.auth.ratelimit import (
    LOGIN_BUSY_RETRY_AFTER,
    MAX_FAILED_ATTEMPTS,
    MAX_WAITING_LOGINS,
    WINDOW,
    LoginGate,
)
from marten.auth.sessions import (
    LOGIN_FORM_COOKIE,
    LOGIN_FORM_MAX_AGE,
    SESSION_COOKIE,
    SessionManager,
    new_session,
)
from marten.config import ConfigurationError, load_settings
from marten.db.models import LoginAttempt
from marten.db.types import utcnow
from marten.events import lifecycle
from marten.events.model import EventType
from marten.events.sinks import SinkType
from marten.main import create_app
from marten.web import login
from marten.web.security import (
    CSRF_HEADER,
    PUBLIC_FORM_MAX_BODY_BYTES,
    PUBLIC_FORM_MAX_FIELDS,
    UNSAFE_METHODS,
    is_public_route,
)
from marten.web.urls import MAX_REDIRECT_LENGTH
from tests.event_fakes import FakeSink

PASSWORD = "correct horse battery staple"  # noqa: S105  # test-only password
WRONG_PASSWORD = "wrong"  # noqa: S105  # test-only password
# Cheap parameters keep the tests fast; verification reads them from the hash.
PASSWORD_HASH = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash(PASSWORD)
OTHER_PASSWORD_HASH = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1).hash("other")
PEER = "203.0.113.5"
PUBLIC_PATHS = {"/login", "/language", "/health", "/favicon.ico"}

_CSRF_FIELD_RE = re.compile(r'name="csrf_token" value="([^"]+)"')


@pytest.fixture
def auth_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A valid environment with a real password hash and a temporary data directory."""
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("DATA_DIR", str(tmp_path))
    return env


@asynccontextmanager
async def running(
    app: FastAPI, base_url: str = "http://test", peer: str = PEER
) -> AsyncIterator[httpx.AsyncClient]:
    """Start the app (database included) and yield a client connecting from ``peer``."""
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=(peer, 40000))
        async with httpx.AsyncClient(transport=transport, base_url=base_url) as client:
            yield client


def new_app() -> FastAPI:
    return create_app(load_settings())


def csrf_token_in(html: str) -> str:
    match = _CSRF_FIELD_RE.search(html)
    assert match is not None, "page has no CSRF field"
    return match.group(1)


def set_cookie(response: httpx.Response, cookie: str = SESSION_COOKIE) -> dict[str, str]:
    """The value and attributes of a ``Set-Cookie`` header, attribute names lower-cased."""
    for header in response.headers.get_list("set-cookie"):
        name, _, rest = header.partition("=")
        if name == cookie:
            value, *attributes = rest.split(";")
            parsed = {"value": value}
            for attribute in attributes:
                key, _, attribute_value = attribute.strip().partition("=")
                parsed[key.lower()] = attribute_value
            return parsed
    raise AssertionError(f"cookie {cookie} not set")


async def submit_password(
    client: httpx.AsyncClient,
    password: str = PASSWORD,
    prefix: str = "",
    headers: dict[str, str] | None = None,
    **fields: str,
) -> httpx.Response:
    page = await client.get(f"{prefix}/login")
    data = {"csrf_token": csrf_token_in(page.text), "password": password, **fields}
    return await client.post(f"{prefix}/login", data=data, headers=headers)


async def sign_in(client: httpx.AsyncClient, prefix: str = "") -> str:
    """Log in and return the CSRF token of the signed-in session."""
    response = await submit_password(client, prefix=prefix)
    assert response.status_code == 303
    home = await client.get(f"{prefix}/")
    assert home.status_code == 200
    return csrf_token_in(home.text)


async def attempts(app: FastAPI) -> list[str]:
    async with app.state.db_sessionmaker() as session:
        result = await session.execute(select(LoginAttempt.client_ip))
        return list(result.scalars())


# --- login and logout --------------------------------------------------------------------


async def test_login_page_sets_a_login_form_cookie(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.get("/login")
    assert response.status_code == 200
    assert 'type="password"' in response.text
    assert '<html lang="en">' in response.text
    cookie = set_cookie(response, LOGIN_FORM_COOKIE)
    assert "httponly" in cookie
    assert cookie["samesite"].lower() == "strict"
    assert cookie["path"] == "/"
    assert cookie["max-age"] == str(int(LOGIN_FORM_MAX_AGE.total_seconds()))
    assert "secure" not in cookie
    assert SESSION_COOKIE not in response.headers["set-cookie"]


async def test_login_form_has_a_hidden_username_for_password_managers(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        page = await client.get("/login")
        assert (
            '<input type="text" name="username" value="marten" autocomplete="username" hidden>'
        ) in page.text
        # The form sends it like a browser does; the login ignores it.
        response = await submit_password(client, username="marten", next="/runs")
    assert response.status_code == 303
    assert response.headers["location"] == "/runs"


async def test_login_page_keeps_an_existing_login_form_cookie(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        first = await client.get("/login")
        second = await client.get("/login")
    assert "set-cookie" not in second.headers
    assert csrf_token_in(first.text) == csrf_token_in(second.text)


async def test_successful_login_signs_in_with_a_new_csrf_token(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        anonymous_token = csrf_token_in((await client.get("/login")).text)
        response = await client.post(
            "/login", data={"csrf_token": anonymous_token, "password": PASSWORD}
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/"
        cookie = set_cookie(response)
        assert "httponly" in cookie
        assert cookie["samesite"].lower() == "strict"
        assert cookie["path"] == "/"
        assert cookie["max-age"] == str(7 * 24 * 3600)
        assert "secure" not in cookie
        assert set_cookie(response, LOGIN_FORM_COOKIE)["max-age"] == "0"
        home = await client.get("/")
    assert home.status_code == 200
    assert "Sign out" in home.text
    signed_in_token = csrf_token_in(home.text)
    assert signed_in_token != anonymous_token
    assert f'"X-CSRF-Token": "{signed_in_token}"' in home.text


async def test_login_page_never_replaces_the_session_cookie(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        session = client.cookies[SESSION_COOKIE]
        # Like a link from another site: SameSite=Strict keeps the session cookie back.
        client.cookies.clear()
        page = await client.get("/login")
        assert page.status_code == 200
        assert SESSION_COOKIE not in page.headers["set-cookie"]
        home = await client.get("/", headers={"Cookie": f"{SESSION_COOKIE}={session}"})
    assert home.status_code == 200


async def test_signed_in_user_is_sent_on_from_the_login_page(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        response = await client.get("/login")
    assert response.status_code == 303
    assert response.headers["location"] == "/"


@pytest.mark.parametrize(
    ("next_value", "expected"),
    [("/marten/runs?page=2", "/marten/runs?page=2"), ("//evil.example/", "/marten/")],
)
async def test_login_redirects_only_to_safe_next(
    auth_env: pytest.MonkeyPatch, next_value: str, expected: str
) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        response = await submit_password(client, prefix="/marten", next=next_value)
    assert response.status_code == 303
    assert response.headers["location"] == expected


async def test_login_form_carries_next(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        page = await client.get("/login", params={"next": "/runs"})
        unsafe = await client.get("/login", params={"next": "https://evil.example"})
    assert 'name="next" value="/runs"' in page.text
    # The login form drops the unsafe value; only the language switcher's field remains.
    assert unsafe.text.count('name="next"') == 1


async def test_wrong_password_is_rejected_recorded_and_logged(
    auth_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    app = new_app()
    async with running(app) as client:
        with caplog.at_level(logging.WARNING):
            response = await submit_password(client, password=WRONG_PASSWORD)
        assert response.status_code == 401
        assert "Wrong password." in response.text
        assert "set-cookie" not in response.headers
        assert (await client.get("/")).status_code == 303
        assert await attempts(app) == [PEER]
    assert f"Failed login from {PEER}" in caplog.text
    assert WRONG_PASSWORD not in caplog.text


async def test_logout_clears_the_session(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = await sign_in(client)
        response = await client.post("/logout", data={"csrf_token": token})
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        assert set_cookie(response)["max-age"] == "0"
        assert (await client.get("/")).status_code == 303


async def test_routes_and_assets_live_under_base_path(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        page = await client.get("/marten/login")
        assert set_cookie(page, LOGIN_FORM_COOKIE)["path"] == "/marten"
        assert 'action="/marten/login"' in page.text
        assert 'href="/marten/static/vendor/pico/pico.min.css"' in page.text
        css = await client.get("/marten/static/vendor/pico/pico.min.css")
        assert css.status_code == 200
        assert "Pico CSS" in css.text
        assert (await client.get("/marten/static/css/app.css")).status_code == 200

        signed_in = await submit_password(client, prefix="/marten")
        assert set_cookie(signed_in)["path"] == "/marten"
        home = await client.get("/marten/")
        token = csrf_token_in(home.text)
        assert 'action="/marten/logout"' in home.text
        response = await client.post("/marten/logout", data={"csrf_token": token})
        assert response.headers["location"] == "/marten/login"


# --- cookie attributes -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "base_url", "trusted", "forwarded_proto", "secure"),
    [
        ("auto", "http://test", None, None, False),
        ("auto", "https://test", None, None, True),
        ("auto", "http://test", PEER, "https", True),
        ("auto", "http://test", None, "https", False),
        ("auto", "http://test", "10.0.0.0/8", "https", False),
        ("true", "http://test", None, None, True),
        ("false", "https://test", None, None, False),
    ],
)
async def test_secure_attribute(
    auth_env: pytest.MonkeyPatch,
    setting: str,
    base_url: str,
    trusted: str | None,
    forwarded_proto: str | None,
    secure: bool,
) -> None:
    auth_env.setenv("SESSION_COOKIE_SECURE", setting)
    if trusted:
        auth_env.setenv("TRUSTED_PROXIES", trusted)
    headers = {"X-Forwarded-Proto": forwarded_proto} if forwarded_proto else {}
    async with running(new_app(), base_url=base_url) as client:
        response = await client.get("/login", headers=headers)
    assert ("secure" in set_cookie(response, LOGIN_FORM_COOKIE)) is secure


async def test_session_max_age_sets_cookie_lifetime(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("SESSION_MAX_AGE", "12h")
    async with running(new_app()) as client:
        response = await submit_password(client)
    assert set_cookie(response)["max-age"] == str(12 * 3600)


# --- session validity --------------------------------------------------------------------


async def test_expired_session_is_rejected(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_env.setenv("SESSION_MAX_AGE", "1h")
    manager = SessionManager(load_settings())
    with monkeypatch.context() as patch:
        two_hours_ago = time.time() - 7200
        patch.setattr(time, "time", lambda: two_hours_ago)
        expired = manager.encode(new_session(subject="owner"))
    fresh = manager.encode(new_session(subject="owner"))
    async with running(new_app()) as client:
        assert (
            await client.get("/", headers={"Cookie": f"{SESSION_COOKIE}={fresh}"})
        ).status_code == 200
        response = await client.get("/", headers={"Cookie": f"{SESSION_COOKIE}={expired}"})
    assert response.status_code == 303


async def test_password_change_revokes_sessions(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        cookie = {"Cookie": f"{SESSION_COOKIE}={client.cookies[SESSION_COOKIE]}"}
    htmx = {**cookie, "HX-Request": "true"}

    auth_env.setenv("APP_PASSWORD_HASH", OTHER_PASSWORD_HASH)
    async with running(new_app()) as client:
        page = await client.get("/runs", headers=cookie)
        fragment = await client.get("/partials/runs", headers=htmx)
        stream = await client.get("/runs/999/log/stream", headers=cookie)
    assert page.status_code == 303
    assert page.headers["location"] == "/login?next=%2Fruns"
    assert fragment.status_code == 401
    assert fragment.headers["hx-redirect"] == "/login"
    assert stream.status_code == 303

    auth_env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    async with running(new_app()) as client:
        assert (await client.get("/runs", headers=cookie)).status_code == 200
        assert (await client.get("/partials/runs", headers=htmx)).status_code == 200
        # The session is accepted: the stream answers for the unknown run.
        assert (await client.get("/runs/999/log/stream", headers=cookie)).status_code == 404


async def test_tampered_session_is_rejected(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        cookie = client.cookies[SESSION_COOKIE]
        client.cookies.clear()
        # Change the first signature character: the last one may only carry padding bits.
        payload, signature = cookie.rsplit(".", 1)
        tampered = f"{payload}.{'B' if signature[0] == 'A' else 'A'}{signature[1:]}"
        response = await client.get("/", headers={"Cookie": f"{SESSION_COOKIE}={tampered}"})
    assert response.status_code == 303


async def test_anonymous_session_does_not_authenticate(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await client.get("/login")
        response = await client.get("/")
    assert response.status_code == 303


# --- CSRF --------------------------------------------------------------------------------


async def test_login_without_csrf_token_is_forbidden(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await client.get("/login")
        missing = await client.post("/login", data={"password": PASSWORD})
        wrong = await client.post("/login", data={"password": PASSWORD, "csrf_token": "nope"})
        assert (await client.get("/")).status_code == 303
    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert "The form expired" in wrong.text


async def test_csrf_token_requires_the_login_form_cookie(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/login")).text)
        client.cookies.clear()
        response = await client.post("/login", data={"password": PASSWORD, "csrf_token": token})
    assert response.status_code == 403
    assert SESSION_COOKIE not in response.headers["set-cookie"]


async def test_session_token_is_not_accepted_by_the_login_form(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        session_token = await sign_in(client)
        response = await client.post(
            "/login", data={"password": PASSWORD, "csrf_token": session_token}
        )
    assert response.status_code == 403


async def test_expired_login_form_is_shown_again_with_a_new_token(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with running(new_app()) as client:
        two_hours_ago = time.time() - 7200
        with monkeypatch.context() as patch:
            patch.setattr(time, "time", lambda: two_hours_ago)
            page = await client.get("/login")
        old_cookie = set_cookie(page, LOGIN_FORM_COOKIE)["value"]
        old_token = csrf_token_in(page.text)
        client.cookies.clear()
        expired = await client.post(
            "/login",
            data={"password": PASSWORD, "csrf_token": old_token, "next": "/runs"},
            headers={"Cookie": f"{LOGIN_FORM_COOKIE}={old_cookie}"},
        )
        assert expired.status_code == 403
        assert "The form expired. Please try again." in expired.text
        assert 'name="next" value="/runs"' in expired.text
        new_token = csrf_token_in(expired.text)
        assert new_token != old_token
        assert SESSION_COOKIE not in expired.headers["set-cookie"]
        retry = await client.post(
            "/login", data={"password": PASSWORD, "csrf_token": new_token, "next": "/runs"}
        )
    assert retry.status_code == 303
    assert retry.headers["location"] == "/runs"


async def test_form_with_a_replaced_session_token_gets_an_error_page(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        stale_token = await sign_in(client)
        client.cookies.clear()  # as if signed out, then signed in again in another tab
        token = await sign_in(client)
        response = await client.post(
            "/logout",
            data={"csrf_token": stale_token},
            headers={"Referer": "http://test/runs?script=hello"},
        )
        still_signed_in = await client.get("/")
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "<h1>Form expired</h1>" in response.text
    assert "Nothing was done" in response.text
    assert '<a href="/runs?script=hello">Back to the previous page</a>' in response.text
    assert csrf_token_in(response.text) == token
    assert "set-cookie" not in response.headers
    assert still_signed_in.status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Referer": "http://evil.example/runs"},
        {"Referer": "http://test/runs/1/rerun"},  # a GET of it would fail
        {"Referer": "http://test/elsewhere"},
    ],
)
async def test_csrf_error_page_links_home_without_a_page_to_return_to(
    auth_env: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        response = await client.post("/logout", data={"csrf_token": "nope"}, headers=headers)
    assert response.status_code == 403
    assert '<a href="/">Back to the start page</a>' in response.text
    assert "evil.example" not in response.text


async def test_csrf_error_page_under_base_path(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        await sign_in(client, prefix="/marten")
        outside = await client.post(
            "/marten/logout", data={"csrf_token": "nope"}, headers={"Referer": "http://test/runs"}
        )
        inside = await client.post(
            "/marten/logout",
            data={"csrf_token": "nope"},
            headers={"Referer": "http://test/marten/runs"},
        )
    assert '<a href="/marten/">Back to the start page</a>' in outside.text
    assert '<a href="/marten/runs">Back to the previous page</a>' in inside.text


async def test_htmx_and_api_requests_keep_the_plain_csrf_error(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        htmx_form = await client.post(
            "/logout", data={"csrf_token": "nope"}, headers={"HX-Request": "true"}
        )
        htmx_header = await client.post(
            "/logout", headers={CSRF_HEADER: "nope", "HX-Request": "true"}
        )
        json_body = await client.post("/logout", json={"csrf_token": "nope"})
        still_signed_in = await client.get("/")
    for response in (htmx_form, htmx_header, json_body):
        assert response.status_code == 403
        assert response.json() == {"detail": "CSRF token missing or invalid"}
    assert still_signed_in.status_code == 200


async def test_htmx_header_carries_the_csrf_token(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = await sign_in(client)
        wrong = await client.post("/logout", headers={CSRF_HEADER: "nope", "HX-Request": "true"})
        assert wrong.status_code == 403
        missing = await client.post("/logout")
        assert missing.status_code == 403
        response = await client.post("/logout", headers={CSRF_HEADER: token})
    assert response.status_code == 303


async def test_form_token_from_another_session_is_forbidden(
    auth_env: pytest.MonkeyPatch,
) -> None:
    app = new_app()
    async with running(app) as first:
        transport = httpx.ASGITransport(app=app, client=(PEER, 40001))
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as second:
            other_token = await sign_in(second)
        await sign_in(first)
        response = await first.post("/logout", data={"csrf_token": other_token})
    assert response.status_code == 403


# --- body size cap -----------------------------------------------------------------------


async def oversized_chunks(taken: list[int]) -> AsyncIterator[bytes]:
    """A streamed login body far above the cap, without ``Content-Length``."""
    for _ in range(64):
        taken.append(1)
        yield b"password=" + b"x" * 4096


async def test_oversized_login_is_rejected_before_parsing(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    async with running(app) as client:
        token = csrf_token_in((await client.get("/login")).text)
        padded = {"csrf_token": token, "password": "x" * (PUBLIC_FORM_MAX_BODY_BYTES + 1)}
        declared = await client.post("/login", data=padded)
        taken: list[int] = []
        chunked = await client.post(
            "/login",
            content=oversized_chunks(taken),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        # Rejected bodies are not login attempts: nothing is recorded or rate-limited.
        assert await attempts(app) == []
        assert (await submit_password(client)).status_code == 303
    assert declared.status_code == 413
    assert chunked.status_code == 413
    assert len(taken) < 64


async def test_login_body_cap_applies_under_base_path(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        response = await client.post(
            "/marten/login", data={"password": "x" * (PUBLIC_FORM_MAX_BODY_BYTES + 1)}
        )
        assert (await submit_password(client, prefix="/marten")).status_code == 303
    assert response.status_code == 413


async def test_login_with_the_longest_next_fits_the_cap(auth_env: pytest.MonkeyPatch) -> None:
    # A 4-byte UTF-8 character becomes 12 characters once percent-encoded.
    next_path = "/" + "\U0001d11e" * (MAX_REDIRECT_LENGTH - 1)
    async with running(new_app()) as client:
        response = await submit_password(client, password="p" * 1024 + PASSWORD, next=next_path)
    # Within the cap: the password check answers (401), not the body limit (413).
    assert response.status_code == 401


async def test_signed_in_forms_are_not_capped(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = await sign_in(client)
        response = await client.post(
            "/logout", data={"csrf_token": token, "padding": "x" * (PUBLIC_FORM_MAX_BODY_BYTES + 1)}
        )
    assert response.status_code == 303


async def test_login_form_field_count_is_capped(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    async with running(app) as client:
        token = csrf_token_in((await client.get("/login")).text)
        extra = {f"f{index}": "" for index in range(PUBLIC_FORM_MAX_FIELDS)}
        response = await client.post(
            "/login", data={"csrf_token": token, "password": WRONG_PASSWORD, **extra}
        )
        assert await attempts(app) == []
    assert response.status_code == 400


async def test_language_switch_body_is_capped(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/login")).text)
        oversized = await client.post(
            "/language",
            data={"csrf_token": token, "language": "x" * (PUBLIC_FORM_MAX_BODY_BYTES + 1)},
        )
        switched = await client.post("/language", data={"csrf_token": token, "language": "pl"})
    assert oversized.status_code == 413
    assert switched.status_code == 303


def test_every_public_form_route_caps_its_body(auth_env: pytest.MonkeyPatch) -> None:
    public_forms = {
        route.path: route.original_route
        for route in iter_route_contexts(new_app().routes)
        if is_public_route(route)
        and isinstance(route.original_route, APIRoute)
        and not UNSAFE_METHODS.isdisjoint(route.original_route.methods or ())
    }
    assert set(public_forms) == {"/login", "/language"}
    for original in public_forms.values():
        assert original.max_body_size == PUBLIC_FORM_MAX_BODY_BYTES
        assert original.form_limits == {"max_fields": PUBLIC_FORM_MAX_FIELDS, "max_files": 0}


# --- rate limiting -----------------------------------------------------------------------


async def test_five_failures_block_the_client_ip(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    async with running(app) as client:
        for _ in range(MAX_FAILED_ATTEMPTS):
            assert (await submit_password(client, password=WRONG_PASSWORD)).status_code == 401
        blocked = await submit_password(client)
        assert blocked.status_code == 429
        assert 0 < int(blocked.headers["retry-after"]) <= WINDOW.total_seconds()
        assert "Too many failed attempts" in blocked.text
        assert "set-cookie" not in blocked.headers
        assert len(await attempts(app)) == MAX_FAILED_ATTEMPTS
    async with running(app, peer="198.51.100.20") as other:
        assert (await submit_password(other)).status_code == 303


async def test_concurrent_guesses_cannot_exceed_the_limit(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    async with running(app) as client:
        token = csrf_token_in((await client.get("/login")).text)
        data = {"csrf_token": token, "password": WRONG_PASSWORD}
        responses = await asyncio.gather(
            *(client.post("/login", data=data) for _ in range(3 * MAX_FAILED_ATTEMPTS))
        )
        recorded = len(await attempts(app))
    # One attempt per client at a time: the others are turned away (busy or rate-limited).
    statuses = sorted(response.status_code for response in responses)
    assert 1 <= recorded <= MAX_FAILED_ATTEMPTS
    assert statuses == [401] * recorded + [429] * (3 * MAX_FAILED_ATTEMPTS - recorded)


async def test_failures_expire_after_the_window(auth_env: pytest.MonkeyPatch) -> None:
    app = new_app()
    async with running(app) as client:
        old = utcnow() - WINDOW - timedelta(seconds=1)
        async with app.state.db_sessionmaker() as session:
            session.add_all(
                LoginAttempt(client_ip=PEER, attempted_at=old) for _ in range(MAX_FAILED_ATTEMPTS)
            )
            await session.commit()
        assert (await submit_password(client, password=WRONG_PASSWORD)).status_code == 401
        # The failure above also deleted the expired attempts.
        assert await attempts(app) == [PEER]
        assert (await submit_password(client)).status_code == 303


async def test_forwarded_for_from_trusted_proxy_names_the_client(
    auth_env: pytest.MonkeyPatch,
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    app = new_app()
    async with running(app) as client:
        await submit_password(
            client, password=WRONG_PASSWORD, headers={"X-Forwarded-For": "198.51.100.7"}
        )
        assert await attempts(app) == ["198.51.100.7"]


async def test_forwarded_for_from_untrusted_peer_is_ignored(
    auth_env: pytest.MonkeyPatch,
) -> None:
    app = new_app()
    async with running(app) as client:
        for index in range(MAX_FAILED_ATTEMPTS):
            spoofed = {"X-Forwarded-For": f"198.51.100.{index}"}
            await submit_password(client, password=WRONG_PASSWORD, headers=spoofed)
        assert await attempts(app) == [PEER] * MAX_FAILED_ATTEMPTS
        blocked = await submit_password(client, headers={"X-Forwarded-For": "198.51.100.99"})
    assert blocked.status_code == 429


async def test_ipv6_clients_share_the_limit_per_64(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    app = new_app()
    async with running(app) as client:
        for index in range(MAX_FAILED_ATTEMPTS):
            rotated = {"X-Forwarded-For": f"2001:db8:1:2::{index + 1:x}"}
            assert (
                await submit_password(client, password=WRONG_PASSWORD, headers=rotated)
            ).status_code == 401
        assert await attempts(app) == ["2001:db8:1:2::/64"] * MAX_FAILED_ATTEMPTS
        same_64 = {"X-Forwarded-For": "2001:db8:1:2:aaaa:bbbb:cccc:dddd"}
        assert (await submit_password(client, headers=same_64)).status_code == 429
        other_64 = {"X-Forwarded-For": "2001:db8:1:3::1"}
        assert (await submit_password(client, headers=other_64)).status_code == 303


async def test_ipv4_mapped_ipv6_client_counts_as_its_ipv4_address(
    auth_env: pytest.MonkeyPatch,
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    app = new_app()
    async with running(app) as client:
        mapped = {"X-Forwarded-For": "::ffff:198.51.100.7"}
        await submit_password(client, password=WRONG_PASSWORD, headers=mapped)
        assert await attempts(app) == ["198.51.100.7"]


async def test_ipv6_failure_logs_and_reports_the_real_address(
    auth_env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    app = new_app()
    async with running(app) as client:
        with caplog.at_level(logging.WARNING, logger="marten.web.login"):
            await submit_password(
                client, password=WRONG_PASSWORD, headers={"X-Forwarded-For": "2001:db8::7"}
            )
    assert "Failed login from 2001:db8::7" in caplog.text


def forwarded_for(address: str) -> dict[str, str]:
    return {"X-Forwarded-For": address}


async def wait_for_waiting(gate: LoginGate, count: int) -> None:
    for _ in range(1000):
        if gate.waiting == count:
            return
        await asyncio.sleep(0.001)
    raise AssertionError(f"expected {count} waiting, got {gate.waiting}")


def blocked_verification(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
    """Make password checks wait for the returned event, then verify for real."""
    release = asyncio.Event()
    real_verify = passwords.verify_password

    async def slow_verify(password_hash: str, password: str) -> bool:
        await release.wait()
        return await real_verify(password_hash, password)

    monkeypatch.setattr(login, "verify_password", slow_verify)
    return release


async def test_login_queue_is_bounded(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    release = blocked_verification(monkeypatch)
    app = new_app()
    gate: LoginGate = app.state.login_gate
    async with running(app) as client:
        page = await client.get("/login")
        token = csrf_token_in(page.text)
        data = {"csrf_token": token, "password": WRONG_PASSWORD, "next": "/scripts"}
        queued = [
            asyncio.create_task(
                client.post("/login", data=data, headers=forwarded_for(f"192.0.2.{index}"))
            )
            for index in range(1 + MAX_WAITING_LOGINS)
        ]
        await wait_for_waiting(gate, MAX_WAITING_LOGINS)

        for busy_client in ("192.0.2.0", "198.51.100.99"):  # same client again, queue full
            busy = await client.post("/login", data=data, headers=forwarded_for(busy_client))
            assert busy.status_code == 429
            assert busy.headers["retry-after"] == str(LOGIN_BUSY_RETRY_AFTER)
            assert "Too many sign-in attempts at once" in busy.text
            # The form stays usable: same CSRF token, cookie kept, next carried on.
            assert csrf_token_in(busy.text) == token
            assert "set-cookie" not in busy.headers
            assert 'name="next" value="/scripts"' in busy.text

        release.set()
        statuses = [response.status_code for response in await asyncio.gather(*queued)]
        assert statuses == [401] * (1 + MAX_WAITING_LOGINS)
        assert gate.waiting == 0
        # Turned-away attempts were not checked, so they are not recorded failures.
        assert len(await attempts(app)) == 1 + MAX_WAITING_LOGINS


async def test_rate_limited_flood_does_not_keep_the_owner_out(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", PEER)
    attacker = forwarded_for("198.51.100.66")
    release = blocked_verification(monkeypatch)
    app = new_app()
    gate: LoginGate = app.state.login_gate
    async with running(app) as client:
        async with app.state.db_sessionmaker() as session:
            session.add_all(
                LoginAttempt(client_ip="198.51.100.66", attempted_at=utcnow())
                for _ in range(MAX_FAILED_ATTEMPTS)
            )
            await session.commit()
        token = csrf_token_in((await client.get("/login")).text)
        guess = {"csrf_token": token, "password": WRONG_PASSWORD}
        # Someone else's check is in progress, so every new attempt would have to wait.
        in_progress = asyncio.create_task(
            client.post("/login", data=guess, headers=forwarded_for("192.0.2.50"))
        )
        flood = await asyncio.gather(
            *(client.post("/login", data=guess, headers=attacker) for _ in range(20))
        )
        assert {response.status_code for response in flood} == {429}
        assert all("Too many failed attempts" in response.text for response in flood)
        assert gate.waiting == 0

        owner = asyncio.create_task(
            client.post(
                "/login",
                data={"csrf_token": token, "password": PASSWORD},
                headers=forwarded_for("192.0.2.10"),
            )
        )
        await wait_for_waiting(gate, 1)
        more_flood = await client.post("/login", data=guess, headers=attacker)
        assert more_flood.status_code == 429
        release.set()
        assert (await in_progress).status_code == 401
        assert (await owner).status_code == 303


# --- route protection --------------------------------------------------------------------


async def test_unauthenticated_page_load_redirects_to_login_with_next(
    auth_env: pytest.MonkeyPatch,
) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        response = await client.get("/marten/", params={"tab": "runs"})
    assert response.status_code == 303
    assert response.headers["location"] == "/marten/login?next=%2Fmarten%2F%3Ftab%3Druns"


async def test_unauthenticated_htmx_request_gets_hx_redirect(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        response = await client.get("/", headers={"HX-Request": "true"})
    assert response.status_code == 401
    assert response.headers["hx-redirect"] == "/login"


async def test_form_post_after_the_session_expired_redirects_to_login(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    auth_env.setenv("SESSION_MAX_AGE", "1h")
    manager = SessionManager(load_settings())
    session = new_session(subject="owner")
    with monkeypatch.context() as patch:
        two_hours_ago = time.time() - 7200
        patch.setattr(time, "time", lambda: two_hours_ago)
        expired = manager.encode(session)
    async with running(new_app()) as client:
        # The token of the expired session no longer matches, but authentication answers first.
        response = await client.post(
            "/scripts/demo/run",
            data={"csrf_token": session.csrf_token},
            headers={
                "Cookie": f"{SESSION_COOKIE}={expired}",
                "Referer": "http://test/scripts/demo?tab=runs",
            },
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/login?next=%2Fscripts%2Fdemo%3Ftab%3Druns"


@pytest.mark.parametrize(
    ("referer", "location"),
    [
        ("http://test/runs/7", "/login?next=%2Fruns%2F7"),
        ("http://TEST:80/runs/7", "/login?next=%2Fruns%2F7"),
        ("https://test/runs/7", "/login"),
        ("http://test:8080/runs/7", "/login"),
        ("http://test:99999/runs/7", "/login"),
        ("http://evil.example/runs/7", "/login"),
        ("http://user@test/runs/7", "/login"),
        ("http://test/runs/../login", "/login"),
        ("http://test/runs/%2e%2e/login", "/login"),
        ("http://test//evil.example/x", "/login"),
        ("http://test/\\evil.example/x", "/login"),
        ("http://test/scripts/demo/run", "/login"),
        ("http://test/runs?script=hello", "/login?next=%2Fruns%3Fscript%3Dhello"),
        ("http://test/static/css/app.css", "/login?next=%2Fstatic%2Fcss%2Fapp.css"),
        ("http://[::1/runs/7", "/login"),
        ("/runs/7", "/login"),
        ("", "/login"),
        (None, "/login"),
    ],
)
async def test_form_post_without_session_takes_next_only_from_a_same_origin_referer(
    auth_env: pytest.MonkeyPatch, referer: str | None, location: str
) -> None:
    headers = {"Referer": referer} if referer is not None else {}
    async with running(new_app()) as client:
        response = await client.post("/runs/1/rerun", data={"csrf_token": "x"}, headers=headers)
    assert response.status_code == 303
    assert response.headers["location"] == location


@pytest.mark.parametrize(
    ("referer", "location"),
    [
        ("http://[::1]/runs/7", "/login?next=%2Fruns%2F7"),
        ("http://[::2]/runs/7", "/login"),
        ("http://test/runs/7", "/login"),
    ],
)
async def test_form_post_referer_with_an_ipv6_host(
    auth_env: pytest.MonkeyPatch, referer: str, location: str
) -> None:
    async with running(new_app(), base_url="http://[::1]") as client:
        response = await client.post(
            "/runs/1/rerun", data={"csrf_token": "x"}, headers={"Referer": referer}
        )
    assert response.status_code == 303
    assert response.headers["location"] == location


async def test_signing_in_after_a_rejected_form_post_returns_to_the_form_page(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        rejected = await client.post(
            "/runs/1/rerun",
            data={"csrf_token": "x"},
            headers={"Referer": "http://test/runs?script=hello"},
        )
        assert rejected.status_code == 303
        login_page = await client.get(rejected.headers["location"])
        assert 'name="next" value="/runs?script=hello"' in login_page.text
        signed_in = await client.post(
            "/login",
            data={
                "csrf_token": csrf_token_in(login_page.text),
                "password": PASSWORD,
                "next": "/runs?script=hello",
            },
        )
        assert signed_in.status_code == 303
        assert signed_in.headers["location"] == "/runs?script=hello"
        assert (await client.get(signed_in.headers["location"])).status_code == 200


@pytest.mark.parametrize(
    ("trusted", "next_kept"), [(PEER, True), ("10.0.0.0/8", False)], ids=["trusted", "untrusted"]
)
async def test_form_post_referer_scheme_follows_trusted_forwarded_proto(
    auth_env: pytest.MonkeyPatch, trusted: str, next_kept: bool
) -> None:
    auth_env.setenv("TRUSTED_PROXIES", trusted)
    headers = {"Referer": "https://test/runs/7", "X-Forwarded-Proto": "https"}
    async with running(new_app()) as client:
        response = await client.post("/runs/1/rerun", data={"csrf_token": "x"}, headers=headers)
    assert response.status_code == 303
    assert response.headers["location"] == ("/login?next=%2Fruns%2F7" if next_kept else "/login")


@pytest.mark.parametrize(
    ("referer", "location"),
    [
        ("http://test/marten/runs/7", "/marten/login?next=%2Fmarten%2Fruns%2F7"),
        ("http://test/runs/7", "/marten/login"),
        ("http://test/marten/scripts/demo/run", "/marten/login"),
    ],
)
async def test_form_post_without_session_under_base_path(
    auth_env: pytest.MonkeyPatch, referer: str, location: str
) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        response = await client.post(
            "/marten/runs/1/rerun", data={"csrf_token": "x"}, headers={"Referer": referer}
        )
    assert response.status_code == 303
    assert response.headers["location"] == location


async def test_sign_out_without_session_lands_on_login_without_next(
    auth_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        response = await client.post(
            "/logout", data={"csrf_token": "x"}, headers={"Referer": "http://test/runs/7"}
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"


async def test_htmx_form_post_without_session_keeps_hx_redirect(
    auth_env: pytest.MonkeyPatch,
) -> None:
    headers = {"HX-Request": "true", "Referer": "http://test/runs/7"}
    async with running(new_app()) as client:
        response = await client.post("/runs/1/rerun", data={"csrf_token": "x"}, headers=headers)
    assert response.status_code == 401
    assert response.headers["hx-redirect"] == "/login"


async def test_non_form_post_without_session_gets_401(auth_env: pytest.MonkeyPatch) -> None:
    headers = {"Referer": "http://test/runs/7"}
    async with running(new_app()) as client:
        response = await client.post("/runs/1/rerun", json={"csrf_token": "x"}, headers=headers)
    assert response.status_code == 401
    assert "location" not in response.headers


async def test_every_route_except_public_ones_requires_authentication(
    auth_env: pytest.MonkeyPatch,
) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    app = new_app()
    public_paths: set[str] = set()
    async with running(app) as client:
        # Included routers are resolved to the routes they serve, with the prefix applied.
        for route in iter_route_contexts(app.routes):
            if isinstance(route.original_route, Mount):
                assert route.name == "static"
                continue
            assert isinstance(route.original_route, APIRoute), (
                f"{route.original_route} bypasses the app dependencies"
            )
            assert route.path is not None
            if is_public_route(route):
                public_paths.add(route.path.removeprefix("/marten"))
                continue
            # "1" fits every path parameter, including int-converted ones such as run ids.
            path = re.sub(r"\{[^}]+\}", "1", route.path)
            for method in route.methods or ():
                response = await client.request(method, path)
                if method in ("GET", "HEAD"):
                    assert response.status_code == 303, f"{method} {path}"
                    assert response.headers["location"].startswith("/marten/login")
                else:
                    assert response.status_code == 401, f"{method} {path}"
    assert public_paths == PUBLIC_PATHS


async def test_health_stays_public(auth_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        assert (await client.get("/health")).status_code == 200


async def test_icons_are_public_and_linked_under_the_base_path(
    auth_env: pytest.MonkeyPatch,
) -> None:
    auth_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        page = await client.get("/marten/login")
        assert 'rel="icon" href="/marten/static/icons/favicon.ico"' in page.text
        touch_link = 'rel="apple-touch-icon" href="/marten/static/icons/apple-touch-icon.png"'
        assert touch_link in page.text
        root = await client.get("/marten/favicon.ico")
        linked = await client.get("/marten/static/icons/favicon.ico")
        touch = await client.get("/marten/static/icons/apple-touch-icon.png")
    assert root.status_code == linked.status_code == touch.status_code == 200
    assert root.headers["content-type"] == "image/vnd.microsoft.icon"
    assert root.content == linked.content
    assert touch.headers["content-type"] == "image/png"


def test_proxy_mode_is_not_available_yet(auth_env: pytest.MonkeyPatch) -> None:
    auth_env.setenv("AUTH_MODE", "proxy")
    auth_env.setenv("TRUSTED_PROXIES", "10.0.0.1")
    with pytest.raises(ConfigurationError, match="AUTH_MODE: proxy is not implemented yet"):
        new_app()


async def test_wrong_password_emits_login_failed(
    auth_env: pytest.MonkeyPatch, monkeypatch: pytest.MonkeyPatch
) -> None:
    sink = FakeSink("seq")
    fake_types = {"seq": SinkType(required_settings=(), create=lambda _settings: sink)}
    monkeypatch.setattr(lifecycle, "SINK_TYPES", fake_types)
    auth_env.setenv("EVENT_SINKS", "seq")
    auth_env.setenv("SEQ_URL", "http://seq:5341")
    async with running(new_app()) as client:
        await submit_password(client, password=WRONG_PASSWORD)
        await submit_password(client)
    (event,) = sink.events
    assert event.type == EventType.LOGIN_FAILED
    assert event.properties["ClientIp"] == PEER
    assert WRONG_PASSWORD not in repr(event)
