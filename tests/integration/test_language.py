"""Tests for the UI language through the app: resolution, the switcher and translated pages."""

import re
from pathlib import Path

import httpx
import pytest

from marten import __version__
from marten.config import ConfigurationError
from marten.web.i18n import LANGUAGE_COOKIE
from marten.web.security import PUBLIC_FORM_MAX_BODY_BYTES
from marten.web.urls import MAX_REDIRECT_LENGTH
from tests.integration.test_auth import (
    PASSWORD_HASH,
    WRONG_PASSWORD,
    csrf_token_in,
    new_app,
    running,
    sign_in,
    submit_password,
)

ONE_YEAR = str(365 * 24 * 3600)


@pytest.fixture
def lang_env(env: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A valid environment with a real password hash and a temporary data directory."""
    env.setenv("APP_PASSWORD_HASH", PASSWORD_HASH)
    env.setenv("DATA_DIR", str(tmp_path))
    return env


def cookie_attributes(header: str) -> dict[str, str]:
    """The value and attributes of one ``Set-Cookie`` header, names lower-cased."""
    value_part, *attributes = header.split(";")
    parsed = {"value": value_part.partition("=")[2]}
    for attribute in attributes:
        key, _, attribute_value = attribute.strip().partition("=")
        parsed[key.lower()] = attribute_value
    return parsed


def language_cookie(response: httpx.Response) -> dict[str, str] | None:
    """The attributes of the ``marten_lang`` cookie set by ``response``, if any."""
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{LANGUAGE_COOKIE}="):
            return cookie_attributes(header)
    return None


# --- language resolution -----------------------------------------------------------------


async def test_login_page_follows_accept_language(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.get("/login", headers={"Accept-Language": "pl-PL,en;q=0.5"})
    assert response.status_code == 200
    assert '<html lang="pl">' in response.text
    assert "<title>Zaloguj · Marten</title>" in response.text
    assert '<label for="password">Hasło</label>' in response.text
    assert ">Zaloguj</button>" in response.text
    assert "Sign in" not in response.text


async def test_unsupported_header_falls_back_to_default(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.get("/login", headers={"Accept-Language": "de, fr;q=0.8"})
    assert '<html lang="en">' in response.text
    assert ">Sign in</button>" in response.text


async def test_default_language_applies_without_preferences(lang_env: pytest.MonkeyPatch) -> None:
    lang_env.setenv("DEFAULT_LANGUAGE", "pl")
    async with running(new_app()) as client:
        response = await client.get("/login")
    assert '<html lang="pl">' in response.text


async def test_cookie_wins_over_accept_language(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        client.cookies.set(LANGUAGE_COOKIE, "en")
        response = await client.get("/login", headers={"Accept-Language": "pl"})
    assert '<html lang="en">' in response.text


async def test_unsupported_cookie_is_ignored(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        client.cookies.set(LANGUAGE_COOKIE, "xx")
        response = await client.get("/login", headers={"Accept-Language": "pl"})
    assert '<html lang="pl">' in response.text


async def test_login_errors_are_translated(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        client.cookies.set(LANGUAGE_COOKIE, "pl")
        response = await submit_password(client, password=WRONG_PASSWORD)
    assert response.status_code == 401
    assert "Nieprawidłowe hasło." in response.text


async def test_home_page_is_translated(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        client.cookies.set(LANGUAGE_COOKIE, "pl")
        response = await client.get("/")
    assert '<html lang="pl">' in response.text
    assert "<h1>Skrypty</h1>" in response.text
    assert ">Wyloguj</button>" in response.text


def test_default_language_without_catalog_stops_startup(lang_env: pytest.MonkeyPatch) -> None:
    lang_env.setenv("DEFAULT_LANGUAGE", "de")
    with pytest.raises(ConfigurationError, match="DEFAULT_LANGUAGE: no catalog for 'de'"):
        new_app()


# --- switcher ----------------------------------------------------------------------------


async def test_switcher_is_on_the_login_page(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.get("/login", params={"next": "/runs"})
    assert 'action="/language"' in response.text
    assert 'name="next" value="/login?next=%2Fruns"' in response.text
    assert re.search(r'name="language" value="pl"\s+lang="pl">Polski</button>', response.text)
    assert 'aria-current="true"' in response.text


async def test_switcher_leaves_out_a_path_too_long_to_return_to(
    lang_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        fits = await client.get("/login", params={"q": "x" * (MAX_REDIRECT_LENGTH - 10)})
        page = await client.get("/login", params={"q": "x" * PUBLIC_FORM_MAX_BODY_BYTES})
        switcher = page.text.partition("<footer")[2]
        # The switcher form stays within the body cap of public forms and still works.
        data = dict(re.findall(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', switcher))
        response = await client.post("/language", data={**data, "language": "pl"})
    assert 'name="next" value="/login?q=xxx' in fits.text
    assert 'name="next" value=""' in switcher
    assert response.status_code == 303
    assert response.headers["location"] == "/"


async def test_switcher_works_on_the_login_page_without_signing_in(
    lang_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/login")).text)
        response = await client.post(
            "/language", data={"csrf_token": token, "language": "pl", "next": "/login"}
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/login"
        cookie = language_cookie(response)
        assert cookie is not None
        assert cookie["value"] == "pl"
        assert cookie["path"] == "/"
        assert cookie["max-age"] == ONE_YEAR
        assert cookie["samesite"].lower() == "lax"
        assert "httponly" in cookie
        assert "secure" not in cookie
        page = await client.get("/login", headers={"Accept-Language": "en"})
    assert '<html lang="pl">' in page.text


async def test_switcher_needs_a_csrf_token(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await client.get("/login")
        missing = await client.post("/language", data={"language": "pl", "next": "/login"})
        wrong = await client.post(
            "/language", data={"csrf_token": "forged", "language": "pl", "next": "/login"}
        )
    assert missing.status_code == 403
    assert wrong.status_code == 403
    assert language_cookie(missing) is None
    assert language_cookie(wrong) is None


async def test_switcher_without_session_is_forbidden(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.post("/language", data={"csrf_token": "x", "language": "pl"})
    assert response.status_code == 403


@pytest.mark.parametrize(
    "next_value",
    [
        "https://evil.example/",
        "//evil.example/",
        "/\\evil.example",
        "/marten/../evil",
        "/elsewhere",
        "",
        "javascript:alert(1)",
    ],
)
async def test_switcher_redirects_only_to_app_paths(
    lang_env: pytest.MonkeyPatch, next_value: str
) -> None:
    lang_env.setenv("BASE_PATH", "/marten")
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/marten/login")).text)
        response = await client.post(
            "/marten/language", data={"csrf_token": token, "language": "pl", "next": next_value}
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/marten/"


async def test_switcher_ignores_unsupported_languages(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/login")).text)
        response = await client.post(
            "/language", data={"csrf_token": token, "language": "xx", "next": "/login"}
        )
    assert response.status_code == 303
    assert response.headers["location"] == "/login"
    assert language_cookie(response) is None


async def test_switcher_under_base_path_for_signed_in_user(lang_env: pytest.MonkeyPatch) -> None:
    lang_env.setenv("BASE_PATH", "/marten")
    async with running(new_app(), base_url="https://test") as client:
        token = await sign_in(client, prefix="/marten")
        home = await client.get("/marten/", params={"tab": "runs"})
        assert 'action="/marten/language"' in home.text
        assert 'name="next" value="/marten/?tab=runs"' in home.text
        response = await client.post(
            "/marten/language",
            data={"csrf_token": token, "language": "pl", "next": "/marten/?tab=runs"},
        )
        assert response.headers["location"] == "/marten/?tab=runs"
        cookie = language_cookie(response)
        assert cookie is not None
        assert cookie["path"] == "/marten"
        assert "secure" in cookie
        page = await client.get("/marten/")
    assert "<h1>Skrypty</h1>" in page.text


async def test_expired_login_form_message_is_translated(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        client.cookies.set(LANGUAGE_COOKIE, "pl")
        await client.get("/login")
        response = await client.post("/login", data={"csrf_token": "stale", "password": "x"})
    assert response.status_code == 403
    assert "Formularz wygasł. Spróbuj ponownie." in response.text


@pytest.mark.parametrize(
    ("language", "texts"),
    [
        ("en", ["<h1>Form expired</h1>", "Nothing was done", "Back to the previous page"]),
        ("pl", ["<h1>Formularz wygasł</h1>", "Nic nie zostało zrobione", "Wróć do poprzedniej"]),
    ],
)
async def test_csrf_error_page_is_translated(
    lang_env: pytest.MonkeyPatch, language: str, texts: list[str]
) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        client.cookies.set(LANGUAGE_COOKIE, language)
        response = await client.post(
            "/logout", data={"csrf_token": "stale"}, headers={"Referer": "http://test/runs"}
        )
    assert response.status_code == 403
    assert f'<html lang="{language}">' in response.text
    for text in texts:
        assert text in response.text


async def test_switcher_with_a_stale_token_on_the_login_page(
    lang_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as client:
        token = csrf_token_in((await client.get("/login")).text)
        response = await client.post(
            "/language",
            data={"csrf_token": "stale", "language": "pl", "next": "/login"},
            headers={"Referer": "http://test/login"},
        )
        retry = await client.post(
            "/language",
            data={"csrf_token": csrf_token_in(response.text), "language": "pl", "next": "/login"},
        )
    assert response.status_code == 403
    assert language_cookie(response) is None
    assert "<h1>Form expired</h1>" in response.text
    assert '<a href="/login">Back to the previous page</a>' in response.text
    assert csrf_token_in(response.text) == token
    assert retry.status_code == 303


async def test_switcher_rejects_a_token_from_another_browser(
    lang_env: pytest.MonkeyPatch,
) -> None:
    async with running(new_app()) as other:
        foreign_token = await sign_in(other)
    async with running(new_app()) as client:
        await client.get("/login")
        response = await client.post(
            "/language", data={"csrf_token": foreign_token, "language": "pl"}
        )
    assert response.status_code == 403


# --- version in the footer -------------------------------------------------------------


async def test_signed_in_pages_show_the_version(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        await sign_in(client)
        response = await client.get("/runs")
    footer = response.text.partition("<footer")[2]
    assert 'class="app-version"' in footer
    assert f"Marten {__version__}" in footer


async def test_login_page_hides_the_version(lang_env: pytest.MonkeyPatch) -> None:
    async with running(new_app()) as client:
        response = await client.get("/login")
    assert response.status_code == 200
    assert "app-version" not in response.text
    assert __version__ not in response.text
