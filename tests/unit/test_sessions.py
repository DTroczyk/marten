"""Tests for signed session cookies."""

import time

import pytest
from itsdangerous import URLSafeTimedSerializer
from pydantic import SecretStr
from starlette.requests import Request

from marten.auth.sessions import (
    LOGIN_FORM_COOKIE,
    LOGIN_FORM_SALT,
    SESSION_SALT,
    SessionManager,
    new_session,
    session_salt,
)
from marten.config import load_settings
from tests.conftest import VALID_HASH, VALID_KEY

OTHER_HASH = "$argon2id$v=19$m=65536,t=3,p=4$b3RoZXJzYWx0$aGFzaGhhc2hoYXNoaGFzaA"


@pytest.fixture
def manager(env: pytest.MonkeyPatch) -> SessionManager:
    env.setenv("SESSION_MAX_AGE", "1h")
    return SessionManager(load_settings())


def test_round_trip(manager: SessionManager) -> None:
    session = new_session(subject="owner")
    assert manager.decode(manager.encode(session)) == session


def test_new_sessions_get_distinct_csrf_tokens() -> None:
    first, second = new_session(None), new_session(None)
    assert first.csrf_token != second.csrf_token
    assert len(first.csrf_token) >= 40
    assert first.subject is None


def test_tampered_cookie_is_rejected(manager: SessionManager) -> None:
    cookie = manager.encode(new_session(subject=None))
    _, timestamp, signature = cookie.split(".")
    forged = URLSafeTimedSerializer("x" * 40, salt=SESSION_SALT).dumps(
        {"subject": "owner", "csrf_token": "t", "issued_at": 0}
    )
    forged_payload = forged.split(".")[0]
    assert manager.decode(f"{forged_payload}.{timestamp}.{signature}") is None
    assert manager.decode(forged) is None
    assert manager.decode(cookie[:-2]) is None
    assert manager.decode("garbage") is None
    assert manager.decode("") is None
    assert manager.decode(None) is None


def test_signed_but_malformed_payload_is_rejected(manager: SessionManager) -> None:
    serializer = URLSafeTimedSerializer(
        VALID_KEY, salt=session_salt(load_settings().app_password_hash)
    )
    assert manager.decode(serializer.dumps({"subject": "owner"})) is None
    assert manager.decode(serializer.dumps(["owner"])) is None


def test_expired_cookie_is_rejected(
    manager: SessionManager, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_hours_ago = time.time() - 7200
    with monkeypatch.context() as patch:
        patch.setattr(time, "time", lambda: two_hours_ago)
        cookie = manager.encode(new_session(subject="owner"))
    assert manager.decode(cookie) is None


def test_session_signed_before_a_password_change_is_rejected(env: pytest.MonkeyPatch) -> None:
    session = new_session(subject="owner")
    cookie = SessionManager(load_settings()).encode(session)
    assert SessionManager(load_settings()).decode(cookie) == session
    env.setenv("APP_PASSWORD_HASH", OTHER_HASH)
    changed = SessionManager(load_settings())
    assert changed.decode(cookie) is None
    assert changed.decode(changed.encode(session)) == session


def test_session_salt_hides_the_password_hash() -> None:
    salt = session_salt(SecretStr(VALID_HASH))
    assert VALID_HASH not in salt
    assert salt.startswith(f"{SESSION_SALT}.")
    assert salt == session_salt(SecretStr(VALID_HASH))
    assert salt != session_salt(SecretStr(OTHER_HASH))


def test_session_without_password_hash_uses_its_own_salt(env: pytest.MonkeyPatch) -> None:
    password_cookie = SessionManager(load_settings()).encode(new_session(subject="owner"))
    env.delenv("APP_PASSWORD_HASH")
    env.setenv("AUTH_MODE", "proxy")
    env.setenv("TRUSTED_PROXIES", "10.0.0.1")
    settings = load_settings()
    assert settings.app_password_hash is None
    manager = SessionManager(settings)
    session = new_session(subject="owner")
    assert manager.decode(manager.encode(session)) == session
    plain_cookie = URLSafeTimedSerializer(VALID_KEY, salt=SESSION_SALT).dumps(session.model_dump())
    assert manager.decode(plain_cookie) is None
    assert manager.decode(password_cookie) is None
    assert session_salt(None) not in {SESSION_SALT, session_salt(SecretStr(VALID_HASH))}


def test_login_form_cookie_is_not_bound_to_the_password(env: pytest.MonkeyPatch) -> None:
    serializer = URLSafeTimedSerializer(VALID_KEY, salt=LOGIN_FORM_SALT)
    form = new_session(subject=None)
    cookie = serializer.dumps(form.model_dump())
    for password_hash in (VALID_HASH, OTHER_HASH):
        env.setenv("APP_PASSWORD_HASH", password_hash)
        request = Request(
            {"type": "http", "headers": [(b"cookie", f"{LOGIN_FORM_COOKIE}={cookie}".encode())]}
        )
        assert SessionManager(load_settings()).load_login_form(request) == form
