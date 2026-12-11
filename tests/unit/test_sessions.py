"""Tests for signed session cookies."""

import time

import pytest
from itsdangerous import URLSafeTimedSerializer

from marten.auth.sessions import SESSION_SALT, SessionManager, new_session
from marten.config import load_settings
from tests.conftest import VALID_KEY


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
    serializer = URLSafeTimedSerializer(VALID_KEY, salt=SESSION_SALT)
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
