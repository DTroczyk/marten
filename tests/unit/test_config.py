"""Tests for loading and validating settings."""

import os
from datetime import timedelta
from ipaddress import ip_network
from pathlib import Path

import pytest

from marten.config import ConfigurationError, check_data_dir_writable, load_settings
from tests.conftest import VALID_HASH, VALID_KEY


def problems(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    with pytest.raises(ConfigurationError) as info:
        load_settings()
    return info.value.problems


def test_defaults(env: pytest.MonkeyPatch) -> None:
    settings = load_settings()
    assert settings.auth_mode == "password"
    assert settings.base_path == ""
    assert settings.tz == "UTC"
    assert settings.default_language == "en"
    assert settings.scripts_dir == Path("/scripts")
    assert settings.data_dir == Path("/data")
    assert settings.config_dir == Path("/config")
    assert settings.keep_runs_default == 3
    assert settings.event_sinks == []
    assert settings.trusted_proxies == []
    assert settings.ssh_port == 22
    assert settings.ssh_key_path == Path("/config/ssh/id_ed25519")
    assert settings.ssh_known_hosts_path == Path("/config/ssh/known_hosts")
    assert settings.session_max_age == timedelta(days=7)


def test_ssh_paths_follow_config_dir(env: pytest.MonkeyPatch) -> None:
    env.setenv("CONFIG_DIR", "/etc/marten")
    settings = load_settings()
    assert settings.ssh_key_path == Path("/etc/marten/ssh/id_ed25519")
    assert settings.ssh_known_hosts_path == Path("/etc/marten/ssh/known_hosts")


def test_missing_secret_key_names_the_variable(env: pytest.MonkeyPatch) -> None:
    env.delenv("APP_SECRET_KEY")
    assert problems(env) == ["APP_SECRET_KEY: required setting is missing"]


def test_all_problems_are_reported_together(env: pytest.MonkeyPatch) -> None:
    env.delenv("APP_SECRET_KEY")
    env.setenv("TZ", "Mars/Olympus")
    env.setenv("KEEP_RUNS_DEFAULT", "500")
    found = problems(env)
    assert len(found) == 3
    assert {p.split(":")[0] for p in found} == {"APP_SECRET_KEY", "TZ", "KEEP_RUNS_DEFAULT"}


def test_short_secret_key_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("APP_SECRET_KEY", "short")
    assert problems(env) == ["APP_SECRET_KEY: must be at least 32 characters long"]


def test_seq_api_key_too_short_to_mask_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("SEQ_API_KEY", "abc")
    assert problems(env) == ["SEQ_API_KEY: must be at least 4 characters long"]


@pytest.mark.parametrize(
    "raw",
    [
        "plain-password",
        "$argon2id",
        "$argon2xx$foo",
        "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ",
        "$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHQ$",
        "$argon2id$v=19$m=65536,t=3$c29tZXNhbHQ$aGFzaGhhc2hoYXNoaGFzaA",
        "$argon2id$v=19$m=lots,t=3,p=4$c29tZXNhbHQ$aGFzaGhhc2hoYXNoaGFzaA",
        "$argon2id$v=19$m=65536,t=3,p=4$c2E$aGFzaGhhc2hoYXNoaGFzaA",
    ],
)
def test_password_hash_must_be_a_complete_argon2_hash(env: pytest.MonkeyPatch, raw: str) -> None:
    env.setenv("APP_PASSWORD_HASH", raw)
    [problem] = problems(env)
    assert (
        problem == "APP_PASSWORD_HASH: must be a complete argon2 hash as printed by hash-password"
    )
    assert raw not in problem


def test_password_hash_required_in_password_mode(env: pytest.MonkeyPatch) -> None:
    env.delenv("APP_PASSWORD_HASH")
    assert problems(env) == ["APP_PASSWORD_HASH: required when AUTH_MODE=password"]


def test_proxy_mode_needs_trusted_proxies_but_no_password(env: pytest.MonkeyPatch) -> None:
    env.delenv("APP_PASSWORD_HASH")
    env.setenv("AUTH_MODE", "proxy")
    assert problems(env) == ["TRUSTED_PROXIES: required when AUTH_MODE=proxy"]
    env.setenv("TRUSTED_PROXIES", "172.18.0.0/16")
    assert load_settings().auth_mode == "proxy"


def test_trusted_proxies_are_parsed(env: pytest.MonkeyPatch) -> None:
    env.setenv("TRUSTED_PROXIES", "10.0.0.1, 172.18.0.0/16,fd00::/8")
    assert load_settings().trusted_proxies == [
        ip_network("10.0.0.1/32"),
        ip_network("172.18.0.0/16"),
        ip_network("fd00::/8"),
    ]


def test_invalid_trusted_proxy_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("TRUSTED_PROXIES", "10.0.0.1,proxy.local")
    [problem] = problems(env)
    assert problem.startswith("TRUSTED_PROXIES: must be comma-separated IP addresses")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", ""),
        ("/", ""),
        ("/marten", "/marten"),
        ("/marten/", "/marten"),
        ("/apps/marten", "/apps/marten"),
    ],
)
def test_base_path_is_normalised(env: pytest.MonkeyPatch, raw: str, expected: str) -> None:
    env.setenv("BASE_PATH", raw)
    assert load_settings().base_path == expected


@pytest.mark.parametrize("raw", ["marten", "/mar ten", "/a//b", "/a/../b", "/a/./b", "/a?x=1"])
def test_invalid_base_path_is_rejected(env: pytest.MonkeyPatch, raw: str) -> None:
    env.setenv("BASE_PATH", raw)
    [problem] = problems(env)
    assert problem.startswith("BASE_PATH:")


def test_event_sinks_are_parsed_and_seq_needs_url(env: pytest.MonkeyPatch) -> None:
    env.setenv("EVENT_SINKS", "Seq, seq")
    assert problems(env) == ["SEQ_URL: required when EVENT_SINKS contains seq"]
    env.setenv("SEQ_URL", "http://seq:5341")
    assert load_settings().event_sinks == ["seq"]


def test_unknown_event_sink_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("EVENT_SINKS", "seq,loki")
    assert problems(env) == ["EVENT_SINKS: unknown event sink(s) loki; available: seq"]


def test_empty_values_count_as_unset(env: pytest.MonkeyPatch) -> None:
    env.setenv("SEQ_URL", "")
    env.setenv("EVENT_SINKS", "")
    settings = load_settings()
    assert settings.seq_url is None
    assert settings.event_sinks == []


def test_session_max_age_uses_duration_format(env: pytest.MonkeyPatch) -> None:
    env.setenv("SESSION_MAX_AGE", "12h")
    assert load_settings().session_max_age == timedelta(hours=12)
    env.setenv("SESSION_MAX_AGE", "3600")
    [problem] = problems(env)
    assert problem.startswith("SESSION_MAX_AGE: invalid duration '3600'")


def test_session_max_age_too_long_is_a_configuration_error(env: pytest.MonkeyPatch) -> None:
    env.setenv("SESSION_MAX_AGE", "99999999999999d")
    [problem] = problems(env)
    assert problem.startswith("SESSION_MAX_AGE: duration is too long")


def test_invalid_language_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("DEFAULT_LANGUAGE", "Polish")
    assert problems(env) == ["DEFAULT_LANGUAGE: must be a language code such as en or pl"]


def test_timezone_property(env: pytest.MonkeyPatch) -> None:
    env.setenv("TZ", "Europe/Warsaw")
    assert load_settings().timezone.key == "Europe/Warsaw"


def test_secret_read_from_file(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("f" * 40 + "\n", encoding="utf-8")
    env.delenv("APP_SECRET_KEY")
    env.setenv("APP_SECRET_KEY_FILE", str(key_file))
    assert load_settings().app_secret_key.get_secret_value() == "f" * 40


def test_secret_and_file_together_is_an_error(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    key_file = tmp_path / "key"
    key_file.write_text("f" * 40, encoding="utf-8")
    env.setenv("APP_SECRET_KEY_FILE", str(key_file))
    assert problems(env) == [
        "APP_SECRET_KEY: set either APP_SECRET_KEY or APP_SECRET_KEY_FILE, not both"
    ]


def test_missing_secret_file_names_the_variable(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env.delenv("APP_SECRET_KEY")
    env.setenv("APP_SECRET_KEY_FILE", str(tmp_path / "missing"))
    [problem] = problems(env)
    assert problem.startswith("APP_SECRET_KEY_FILE: cannot read")


def test_secrets_never_appear_in_repr_or_errors(env: pytest.MonkeyPatch) -> None:
    env.setenv("SEQ_API_KEY", "seq-api-key-value")
    settings = load_settings()
    for text in (repr(settings), str(settings)):
        assert VALID_KEY not in text
        assert VALID_HASH not in text
        assert "seq-api-key-value" not in text

    env.setenv("APP_SECRET_KEY", "too-short-secret")
    with pytest.raises(ConfigurationError) as info:
        load_settings()
    assert "too-short-secret" not in str(info.value)


def test_session_cookie_secure_defaults_to_auto(env: pytest.MonkeyPatch) -> None:
    assert load_settings().session_cookie_secure == "auto"


@pytest.mark.parametrize(("raw", "expected"), [("TRUE", "true"), (" false ", "false")])
def test_session_cookie_secure_is_normalised(
    env: pytest.MonkeyPatch, raw: str, expected: str
) -> None:
    env.setenv("SESSION_COOKIE_SECURE", raw)
    assert load_settings().session_cookie_secure == expected


def test_invalid_session_cookie_secure_is_rejected(env: pytest.MonkeyPatch) -> None:
    env.setenv("SESSION_COOKIE_SECURE", "yes")
    [problem] = problems(env)
    assert problem.startswith("SESSION_COOKIE_SECURE: ")
    assert "'auto'" in problem


needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any folder")


def test_writable_data_dir_passes_and_is_created(tmp_path: Path) -> None:
    data_dir = tmp_path / "missing" / "data"
    check_data_dir_writable(data_dir)
    assert data_dir.is_dir()
    check_data_dir_writable(data_dir)


@needs_non_root
def test_data_dir_without_write_permission_is_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.mkdir(mode=0o500)
    try:
        with pytest.raises(ConfigurationError) as info:
            check_data_dir_writable(data_dir)
    finally:
        data_dir.chmod(0o700)
    [problem] = info.value.problems
    assert problem.startswith(f"DATA_DIR: {data_dir} is not writable; ")
    assert f"uid {os.geteuid()} (gid {os.getegid()})" in problem


@needs_non_root
def test_data_dir_that_cannot_be_created_is_rejected(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    parent.mkdir(mode=0o500)
    try:
        with pytest.raises(ConfigurationError) as info:
            check_data_dir_writable(parent / "data")
    finally:
        parent.chmod(0o700)
    [problem] = info.value.problems
    assert problem.startswith(f"DATA_DIR: cannot create {parent / 'data'} (Permission denied); ")
    assert f"uid {os.geteuid()}" in problem


def test_data_dir_that_is_a_file_is_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.write_text("")
    with pytest.raises(ConfigurationError, match=r"DATA_DIR: cannot create .*\(File exists\)"):
        check_data_dir_writable(data_dir)
