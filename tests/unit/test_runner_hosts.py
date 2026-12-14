"""Tests for looking up hosts by name from the settings."""

from pathlib import Path

import pytest

from marten.config import Settings, load_settings
from marten.runner.hosts import SSH_HOST_NAME, HostConfig, hosts_from_settings


def test_no_hosts_without_ssh_host(env: pytest.MonkeyPatch) -> None:
    assert hosts_from_settings(load_settings()) == {}


def test_ssh_settings_define_the_host_named_host(env: pytest.MonkeyPatch) -> None:
    env.setenv("SSH_HOST", "nas.example")
    env.setenv("SSH_PORT", "2222")
    env.setenv("SSH_USER", "runner")
    env.setenv("CONFIG_DIR", "/etc/marten")
    assert hosts_from_settings(load_settings()) == {
        SSH_HOST_NAME: HostConfig(
            name="host",
            address="nas.example",
            port=2222,
            user="runner",
            key_path=Path("/etc/marten/ssh/id_ed25519"),
            known_hosts_path=Path("/etc/marten/ssh/known_hosts"),
        )
    }


def test_explicit_key_paths_and_default_user(env: pytest.MonkeyPatch) -> None:
    env.setenv("SSH_HOST", "nas.example")
    env.setenv("SSH_KEY_PATH", "/keys/marten")
    env.setenv("SSH_KNOWN_HOSTS_PATH", "/keys/known_hosts")
    host = hosts_from_settings(load_settings())["host"]
    assert host.port == 22
    assert host.user is None
    assert host.key_path == Path("/keys/marten")
    assert host.known_hosts_path == Path("/keys/known_hosts")


def test_unvalidated_settings_without_key_paths_are_refused() -> None:
    settings = Settings.model_construct(ssh_host="nas.example", ssh_key_path=None)
    with pytest.raises(ValueError, match="load_settings"):
        hosts_from_settings(settings)
