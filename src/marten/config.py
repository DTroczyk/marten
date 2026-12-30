"""Application settings, loaded from environment variables (spec §6).

This is the only module that reads the process environment.
"""

import os
import re
import sys
from datetime import timedelta
from ipaddress import IPv4Network, IPv6Network, ip_network
from pathlib import Path
from typing import Annotated, Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from argon2 import extract_parameters
from argon2.exceptions import InvalidHashError
from pydantic import (
    AnyHttpUrl,
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic.fields import FieldInfo
from pydantic_core import ErrorDetails
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

from marten.durations import parse_duration
from marten.events.sinks import SINK_TYPES
from marten.masking import MIN_SECRET_LENGTH

SECRET_FIELDS = ("app_password_hash", "app_secret_key", "seq_api_key", "notify_urls")
"""Settings that may also be given as ``<NAME>_FILE`` and are never logged or shown."""

MIN_SECRET_KEY_LENGTH = 32
MIN_SALT_BYTES = 8
MIN_HASH_BYTES = 4
"""Smallest salt and hash the argon2 specification allows."""

INHERITED_SCRIPT_VARIABLES = ("PATH", "HOME", "LANG", "LC_ALL")
"""Variables of the app's own environment that local scripts inherit (spec §4).

Nothing else leaks to scripts; ``TZ`` comes from the validated setting instead.
"""

_BASE_PATH_RE = re.compile(r"^(/[A-Za-z0-9._~-]+)+$")
_HEADER_NAME_RE = re.compile(r"^[A-Za-z0-9-]+$")
_LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(_[A-Z]{2})?$")

IPNetwork = IPv4Network | IPv6Network


class ConfigurationError(Exception):
    """Raised when the settings are invalid; ``problems`` holds one line per problem."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("invalid configuration:\n" + "\n".join(f"  - {p}" for p in problems))


class _SecretFilesSource(PydanticBaseSettingsSource):
    """Reads ``<NAME>_FILE`` variables (Docker/Compose secrets) for secret settings."""

    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        """Not used: values are collected in ``__call__``."""
        return None, field_name, False

    def __call__(self) -> dict[str, Any]:
        values: dict[str, Any] = {}
        problems: list[str] = []
        for name in SECRET_FIELDS:
            env_name = name.upper()
            file_var = f"{env_name}_FILE"
            path = os.environ.get(file_var)
            if not path:
                continue
            if os.environ.get(env_name):
                problems.append(f"{env_name}: set either {env_name} or {file_var}, not both")
                continue
            try:
                values[name] = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
            except OSError as exc:
                problems.append(f"{file_var}: cannot read {path}: {exc.strerror}")
        if problems:
            raise ConfigurationError(problems)
        return values


def _is_argon2_hash(value: str) -> bool:
    """Whether ``value`` is a well-formed argon2 hash, so a typo cannot lock the owner out."""
    try:
        parameters = extract_parameters(value)
    except InvalidHashError:
        return False
    return parameters.salt_len >= MIN_SALT_BYTES and parameters.hash_len >= MIN_HASH_BYTES


def _split_list(value: object) -> object:
    """Turn a comma-separated environment value into a list of non-empty items."""
    if isinstance(value, str):
        return [item.strip() for item in value.split(",") if item.strip()]
    return value


class Settings(BaseSettings):
    """All configuration of the app. Construct it with :func:`load_settings`."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        env_ignore_empty=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

    auth_mode: Literal["password", "proxy"] = "password"
    app_password_hash: SecretStr | None = None
    app_secret_key: SecretStr
    auth_proxy_header: str = "Remote-User"
    auth_proxy_logout_url: AnyHttpUrl | None = None
    trusted_proxies: Annotated[list[IPNetwork], NoDecode] = Field(default_factory=list)

    base_path: str = ""
    public_url: AnyHttpUrl | None = None

    tz: str = "UTC"
    default_language: str = "en"

    scripts_dir: Path = Path("/scripts")
    data_dir: Path = Path("/data")
    config_dir: Path = Path("/config")
    keep_runs_default: int = Field(default=3, ge=1, le=100)

    event_sinks: Annotated[list[str], NoDecode] = Field(default_factory=list)
    seq_url: AnyHttpUrl | None = None
    seq_api_key: SecretStr | None = None

    ssh_host: str | None = None
    ssh_port: int = Field(default=22, ge=1, le=65535)
    ssh_user: str | None = None
    ssh_key_path: Path | None = None
    ssh_known_hosts_path: Path | None = None

    notify_urls: SecretStr | None = None
    session_max_age: timedelta = timedelta(days=7)
    session_cookie_secure: Literal["auto", "true", "false"] = "auto"

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Read init arguments, then environment variables, then ``<NAME>_FILE`` secrets."""
        return init_settings, env_settings, _SecretFilesSource(settings_cls)

    @field_validator("app_password_hash")
    @classmethod
    def _check_password_hash(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not _is_argon2_hash(value.get_secret_value()):
            msg = "must be a complete argon2 hash as printed by hash-password"
            raise ValueError(msg)
        return value

    @field_validator("app_secret_key")
    @classmethod
    def _check_secret_key(cls, value: SecretStr) -> SecretStr:
        if len(value.get_secret_value()) < MIN_SECRET_KEY_LENGTH:
            msg = f"must be at least {MIN_SECRET_KEY_LENGTH} characters long"
            raise ValueError(msg)
        return value

    @field_validator("seq_api_key")
    @classmethod
    def _check_seq_api_key(cls, value: SecretStr | None) -> SecretStr | None:
        # Shorter values could not be masked in events and logs (see masking.py).
        if value is not None and len(value.get_secret_value()) < MIN_SECRET_LENGTH:
            msg = f"must be at least {MIN_SECRET_LENGTH} characters long"
            raise ValueError(msg)
        return value

    @field_validator("auth_proxy_header")
    @classmethod
    def _check_header_name(cls, value: str) -> str:
        if not _HEADER_NAME_RE.fullmatch(value):
            msg = "must be an HTTP header name (letters, digits and -)"
            raise ValueError(msg)
        return value

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _parse_trusted_proxies(cls, value: object) -> object:
        items = _split_list(value)
        if not isinstance(items, list):
            return items
        try:
            return [
                ip_network(item, strict=False) if isinstance(item, str) else item for item in items
            ]
        except ValueError as exc:
            msg = f"must be comma-separated IP addresses or CIDR ranges ({exc})"
            raise ValueError(msg) from exc

    @field_validator("base_path", mode="before")
    @classmethod
    def _normalise_base_path(cls, value: object) -> object:
        if not isinstance(value, str):
            return value
        path = value.strip().rstrip("/")
        if path and (
            not _BASE_PATH_RE.fullmatch(path) or "/../" in f"{path}/" or "/./" in f"{path}/"
        ):
            msg = "must look like /marten or /apps/marten (letters, digits, . _ ~ -)"
            raise ValueError(msg)
        return path

    @field_validator("tz")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            msg = f"unknown time zone {value!r}; use an IANA name such as Europe/Warsaw"
            raise ValueError(msg) from exc
        return value

    @field_validator("default_language")
    @classmethod
    def _check_language(cls, value: str) -> str:
        if not _LANGUAGE_RE.fullmatch(value):
            msg = "must be a language code such as en or pl"
            raise ValueError(msg)
        return value

    @field_validator("event_sinks", mode="before")
    @classmethod
    def _parse_event_sinks(cls, value: object) -> object:
        items = _split_list(value)
        if not isinstance(items, list):
            return items
        names = list(dict.fromkeys(str(item).lower() for item in items))
        unknown = [name for name in names if name not in SINK_TYPES]
        if unknown:
            available = ", ".join(SINK_TYPES)
            msg = f"unknown event sink(s) {', '.join(unknown)}; available: {available}"
            raise ValueError(msg)
        return names

    @field_validator("session_max_age", mode="before")
    @classmethod
    def _parse_session_max_age(cls, value: object) -> object:
        return parse_duration(value) if isinstance(value, str) else value

    @field_validator("session_cookie_secure", mode="before")
    @classmethod
    def _normalise_cookie_secure(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def _check_combinations(self) -> "Settings":
        problems: list[str] = []
        if self.auth_mode == "password" and self.app_password_hash is None:
            problems.append("APP_PASSWORD_HASH: required when AUTH_MODE=password")
        if self.auth_mode == "proxy" and not self.trusted_proxies:
            problems.append("TRUSTED_PROXIES: required when AUTH_MODE=proxy")
        problems.extend(self._missing_sink_settings())
        if problems:
            raise ValueError("; ".join(problems))
        if self.ssh_key_path is None:
            self.ssh_key_path = self.config_dir / "ssh" / "id_ed25519"
        if self.ssh_known_hosts_path is None:
            self.ssh_known_hosts_path = self.config_dir / "ssh" / "known_hosts"
        return self

    def _missing_sink_settings(self) -> list[str]:
        """Problems for listed event sinks whose required settings are not set."""
        return [
            f"{setting.upper()}: required when EVENT_SINKS contains {name}"
            for name in self.event_sinks
            for setting in SINK_TYPES[name].required_settings
            if getattr(self, setting) is None
        ]

    @property
    def timezone(self) -> ZoneInfo:
        """The configured time zone, used for cron evaluation and display."""
        return ZoneInfo(self.tz)


def _describe(error: ErrorDetails) -> list[str]:
    """Turn one pydantic error into readable lines that name the environment variable."""
    location = error.get("loc", ())
    if not location:
        # Cross-field errors already name their variables.
        message = str(error.get("msg", "")).removeprefix("Value error, ")
        return message.split("; ")
    variable = str(location[0]).upper()
    if error.get("type") == "missing":
        return [f"{variable}: required setting is missing"]
    message = str(error.get("msg", "")).removeprefix("Value error, ")
    return [f"{variable}: {message}"]


def _app_venv_bin() -> str | None:
    """The bin folder of the virtualenv the app runs in, or ``None`` outside one."""
    if sys.prefix == sys.base_prefix:
        return None
    return os.path.normpath(Path(sys.prefix) / "bin")


def _script_path(path: str) -> str:
    """``PATH`` without the app's virtualenv, so ``uv run`` cannot pick the app's Python."""
    venv_bin = _app_venv_bin()
    folders = path.split(os.pathsep)
    return os.pathsep.join(
        folder for folder in folders if folder and os.path.normpath(folder) != venv_bin
    )


def inherited_script_environment() -> dict[str, str]:
    """The allowlisted variables of the app's environment, passed on to local scripts.

    The app's virtualenv is taken out of ``PATH``: scripts get their own environments.
    """
    inherited = {
        name: os.environ[name] for name in INHERITED_SCRIPT_VARIABLES if name in os.environ
    }
    if "PATH" in inherited:
        inherited["PATH"] = _script_path(inherited["PATH"])
    return inherited


def load_settings() -> Settings:
    """Load and validate settings from the environment.

    Raises :class:`ConfigurationError` listing every problem; input values are never included,
    so secrets cannot leak into the message.
    """
    try:
        return Settings()  # type: ignore[call-arg]  # values come from the environment
    except ValidationError as exc:
        problems = [line for error in exc.errors(include_input=False) for line in _describe(error)]
        raise ConfigurationError(problems) from None


def secret_setting_values(settings: Settings) -> dict[str, str]:
    """The app's own secret values by variable name, masked in events and shown run data as a
    safety net.

    Each URL in ``NOTIFY_URLS`` is a secret of its own too, since it can appear alone.
    """
    secrets: dict[str, str] = {}
    for name in SECRET_FIELDS:
        value = getattr(settings, name)
        if value is not None:
            secrets[name.upper()] = value.get_secret_value()
    notify_urls = secrets.get("NOTIFY_URLS", "").split(",")
    for number, url in enumerate(notify_urls, start=1):
        if url.strip():
            secrets[f"NOTIFY_URLS item {number}"] = url.strip()
    return secrets


def check_data_dir_writable(data_dir: Path) -> None:
    """Create ``data_dir`` if needed and check that this process can write to it.

    Started with an explicit non-root ``user:``, the image entrypoint does not fix the
    ownership of ``/data``; without this check the app would fail later with a database
    traceback. ``os.access`` is used instead of writing a probe file: it is cheap, leaves
    nothing behind and reports both a wrong owner or mode and a read-only mount.
    Raises :class:`ConfigurationError` naming the directory and the user the app runs as.
    """
    uid, gid = os.geteuid(), os.getegid()
    hint = (
        f"the app runs as uid {uid} (gid {gid}); make the folder writable by that user, "
        "e.g. chown it to that uid on the host, or start the container without `user:` "
        "so that the entrypoint sets the ownership from PUID/PGID"
    )
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigurationError(
            [f"DATA_DIR: cannot create {data_dir} ({reason}); {hint}"]
        ) from None
    if not os.access(data_dir, os.W_OK | os.X_OK):
        raise ConfigurationError([f"DATA_DIR: {data_dir} is not writable; {hint}"])
