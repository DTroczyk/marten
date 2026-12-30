"""Shared fixtures: an isolated, valid environment for settings."""

import os
from collections.abc import Iterator

import pytest

from marten.config import SECRET_FIELDS, Settings

VALID_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2hoYXNoaGFzaA"
VALID_KEY = "k" * 40

needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses file permissions")
"""Marks a test that relies on file permissions, which root is not subject to."""


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch) -> Iterator[pytest.MonkeyPatch]:
    """Clear every setting from the environment, then set the minimal valid configuration."""
    for name in Settings.model_fields:
        monkeypatch.delenv(name.upper(), raising=False)
    for name in SECRET_FIELDS:
        monkeypatch.delenv(f"{name.upper()}_FILE", raising=False)
    monkeypatch.setenv("APP_PASSWORD_HASH", VALID_HASH)
    monkeypatch.setenv("APP_SECRET_KEY", VALID_KEY)
    yield monkeypatch
