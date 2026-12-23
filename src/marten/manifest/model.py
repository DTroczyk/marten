"""Pydantic model of ``script.yaml`` (spec §4) and its validation.

Validation needs to know the script folder (local commands must exist inside it) and the
names of the configured hosts, so manifests are validated through :func:`load_manifest`.
The manifest package knows nothing about SSH: host names are passed in by the caller.
"""

import math
import re
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Annotated, Literal

from croniter import CroniterBadDateError, croniter
from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    WithJsonSchema,
    field_validator,
    model_validator,
)
from pydantic_core import ErrorDetails

from marten.durations import DURATION_PATTERN, parse_duration

LOCAL_TARGET = "local"
"""The ``run.target`` that runs a script inside the app container."""

HOST_NAME_PATTERN = r"^[a-z][a-z0-9_-]*$"
PARAM_NAME_PATTERN = r"^[a-z][a-z0-9_]*$"
SECRET_NAME_PATTERN = r"^[A-Z_][A-Z0-9_]*$"  # noqa: S105  # a pattern for key names, not a secret
LOCAL_COMMAND_SUFFIXES = frozenset({".py", ".sh"})
"""File extensions a local ``run.command`` may have; the runner maps them to interpreters."""

CRON_FIELDS = 5
DEFAULT_TIMEOUT = timedelta(hours=1)
_CRON_PROBE_START = datetime(2000, 1, 1, tzinfo=UTC)
MIN_KEEP_RUNS = 1
MAX_KEEP_RUNS = 100
MAX_REPORTED_ERRORS = 50
"""Validation errors listed for one manifest; the rest are summed up in one more error."""

# YAML is typed, so values are not coerced (``name: 123`` is an error, not "123").
_CONFIG = ConfigDict(extra="forbid", strict=True, use_attribute_docstrings=True)

_MESSAGES = {
    "extra_forbidden": "unknown field",
    "missing": "required field is missing",
    "union_tag_not_found": "parameter needs a type: text, textarea, number, checkbox or select",
}


@dataclass(frozen=True)
class ManifestContext:
    """What validation needs to know beyond the manifest itself."""

    script_dir: Path
    host_names: frozenset[str]


@dataclass(frozen=True)
class ManifestError:
    """One validation problem; ``location`` is a dotted field path, empty for the whole file."""

    location: str
    message: str

    def __str__(self) -> str:
        return f"{self.location}: {self.message}" if self.location else self.message


class InvalidManifestError(Exception):
    """Raised by :func:`load_manifest`; ``errors`` lists every problem found."""

    def __init__(self, errors: Collection[ManifestError]) -> None:
        self.errors = tuple(errors)
        super().__init__("; ".join(str(error) for error in self.errors))


def _context(info: ValidationInfo) -> ManifestContext:
    if not isinstance(info.context, ManifestContext):
        msg = "manifests must be validated through load_manifest()"
        raise TypeError(msg)
    return info.context


def resolve_local_command(script_dir: Path, command: str) -> Path:
    """Return the file a local ``run.command`` points to, without checking that it exists.

    Raises ``ValueError`` for absolute paths, ``..`` and paths that resolve outside the
    script folder (for example through a symlink).
    """
    path = PurePosixPath(command)
    if path.is_absolute():
        msg = "must be a path relative to the script folder, not an absolute path"
        raise ValueError(msg)
    if ".." in path.parts:
        msg = "must not contain '..'; the file must be inside the script folder"
        raise ValueError(msg)
    try:
        root = script_dir.resolve()
        resolved = (root / path).resolve()
    except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop on Python 3.12
        msg = "cannot be resolved (check for symlink loops)"
        raise ValueError(msg) from exc
    if not resolved.is_relative_to(root):
        msg = "resolves outside the script folder (check for symlinks)"
        raise ValueError(msg)
    return resolved


def _check_local_command(script_dir: Path, command: str) -> None:
    suffix = PurePosixPath(command).suffix
    if suffix not in LOCAL_COMMAND_SUFFIXES:
        allowed = " or ".join(sorted(LOCAL_COMMAND_SUFFIXES))
        msg = f"local scripts must be {allowed} files, got {command!r}"
        raise ValueError(msg)
    resolved = resolve_local_command(script_dir, command)
    try:
        exists = resolved.is_file()
    except OSError as exc:
        msg = f"file {command!r} cannot be accessed: {exc.strerror}"
        raise ValueError(msg) from exc
    if not exists:
        msg = f"file {command!r} not found in the script folder"
        raise ValueError(msg)


def _unknown_target_message(target: str, host_names: frozenset[str]) -> str:
    if host_names:
        configured = ", ".join(sorted(host_names))
        return f"host {target!r} is not configured; use {LOCAL_TARGET!r} or one of: {configured}"
    return (
        f"host {target!r} is not configured (no hosts are); use {LOCAL_TARGET!r} "
        "or configure a host: SSH_HOST defines the host named 'host'"
    )


_LONE_SURROGATE = re.compile("[\ud800-\udfff]")


def has_lone_surrogate(value: str) -> bool:
    """Whether ``value`` contains a lone surrogate (U+D800 to U+DFFF), which is not valid
    Unicode text and cannot be encoded as UTF-8 (e.g. ``"\\ud800"`` in YAML or JSON)."""
    return _LONE_SURROGATE.search(value) is not None


def _check_text(value: str) -> str:
    if "\0" in value:
        msg = "must not contain NUL characters"
        raise ValueError(msg)
    if has_lone_surrogate(value):
        msg = "must not contain lone surrogates (U+D800 to U+DFFF)"
        raise ValueError(msg)
    return value


Text = Annotated[str, AfterValidator(_check_text)]
"""Text a run may get as a parameter value: without NUL characters or lone surrogates."""


class _ParamBase(BaseModel):
    model_config = _CONFIG

    name: Annotated[str, Field(pattern=PARAM_NAME_PATTERN)]
    """Passed to the script as `PARAM_<NAME>`."""
    label: Annotated[str, Field(min_length=1)]
    """Shown in the run form."""
    required: bool = False
    help: str | None = None
    """Hint shown below the field."""


class TextParam(_ParamBase):
    """A single-line text field."""

    type: Literal["text"]
    default: Text | None = None


class TextareaParam(_ParamBase):
    """A multi-line text field."""

    type: Literal["textarea"]
    default: Text | None = None


def _check_number(value: object) -> object:
    # One clear error instead of one per member of the int | float union.
    if value is None:
        return value
    if not isinstance(value, int | float) or isinstance(value, bool):
        msg = "must be a number"
        raise ValueError(msg)
    if not math.isfinite(value):
        msg = "must be a finite number"
        raise ValueError(msg)
    return value


class NumberParam(_ParamBase):
    """A number field."""

    type: Literal["number"]
    default: Annotated[int | float | None, BeforeValidator(_check_number)] = None


class CheckboxParam(_ParamBase):
    """A checkbox; passed to the script as `true` or `false`."""

    type: Literal["checkbox"]
    default: bool | None = None


class SelectParam(_ParamBase):
    """A choice from a fixed list of options."""

    type: Literal["select"]
    options: Annotated[list[Text], Field(min_length=1)]
    default: str | None = None

    @field_validator("options")
    @classmethod
    def _check_unique_options(cls, options: list[str]) -> list[str]:
        if len(set(options)) != len(options):
            msg = "options must be unique"
            raise ValueError(msg)
        return options

    @field_validator("default")
    @classmethod
    def _check_default_is_an_option(cls, default: str | None, info: ValidationInfo) -> str | None:
        options = info.data.get("options")
        if default is not None and options is not None and default not in options:
            msg = f"default {default!r} is not one of the options"
            raise ValueError(msg)
        return default


Param = Annotated[
    TextParam | TextareaParam | NumberParam | CheckboxParam | SelectParam,
    Field(discriminator="type"),
]
_PARAM_TYPES = frozenset({"text", "textarea", "number", "checkbox", "select"})


class RunSpec(BaseModel):
    """Where and what to run."""

    model_config = _CONFIG

    target: Annotated[str, Field(pattern=HOST_NAME_PATTERN)]
    """`local` or the name of a configured host, e.g. `host`."""
    command: Annotated[str, Field(min_length=1)]
    """Local: a .py or .sh file relative to the script folder. Host: the full command line."""

    @field_validator("target")
    @classmethod
    def _check_target(cls, target: str, info: ValidationInfo) -> str:
        host_names = _context(info).host_names
        if target != LOCAL_TARGET and target not in host_names:
            raise ValueError(_unknown_target_message(target, host_names))
        return target

    @field_validator("command")
    @classmethod
    def _check_command(cls, command: str, info: ValidationInfo) -> str:
        target = info.data.get("target")
        if target == LOCAL_TARGET:
            _check_local_command(_context(info).script_dir, command)
        elif target is not None and not command.strip():
            msg = "must not be blank"
            raise ValueError(msg)
        return command


class Schedule(BaseModel):
    """When the script runs on its own."""

    model_config = _CONFIG

    cron: str | None = None
    """Five-field cron expression evaluated in the configured time zone, e.g. `30 2 * * *`."""

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, cron: str | None) -> str | None:
        if cron is None:
            return None
        fields = len(cron.split())
        if fields != CRON_FIELDS:
            msg = f"must have exactly {CRON_FIELDS} fields (minute hour day month weekday)"
            msg += f", got {fields}"
            raise ValueError(msg)
        if not croniter.is_valid(cron):
            msg = f"invalid cron expression {cron!r}"
            raise ValueError(msg)
        try:
            croniter(cron, _CRON_PROBE_START).get_next(datetime)
        except CroniterBadDateError as exc:
            msg = f"cron expression {cron!r} never matches a date"
            raise ValueError(msg) from exc
        return cron


def _parse_timeout(value: object) -> object:
    if isinstance(value, str):
        return parse_duration(value)
    msg = "must be a duration such as 30s, 15m, 2h or 1d"
    raise ValueError(msg)


Duration = Annotated[
    timedelta,
    BeforeValidator(_parse_timeout),
    WithJsonSchema({"type": "string", "pattern": DURATION_PATTERN, "examples": ["30s", "15m"]}),
]


class ScriptManifest(BaseModel):
    """The contents of a valid `script.yaml`."""

    model_config = _CONFIG | ConfigDict(title="Marten script manifest (script.yaml)")

    name: Annotated[str, Field(min_length=1)]
    """Display name."""
    description: str | None = None
    run: RunSpec
    params: list[Param] = Field(default_factory=list)
    """Parameters asked for in the run form."""
    schedule: Schedule = Field(default_factory=Schedule)
    timeout: Duration = Field(default=DEFAULT_TIMEOUT, json_schema_extra={"default": "1h"})
    """Maximum run time: a whole number with s, m, h or d, e.g. `30s`, `15m`, `2h`."""
    keep_runs: Annotated[int, Field(ge=MIN_KEEP_RUNS, le=MAX_KEEP_RUNS)] | None = None
    """Number of runs whose logs are kept; when omitted, `KEEP_RUNS_DEFAULT` applies."""
    concurrency: Literal["skip", "queue"] = "skip"
    """What happens when the script is triggered while it is running."""
    secrets: list[Annotated[str, Field(pattern=SECRET_NAME_PATTERN)]] = Field(default_factory=list)
    """Names of keys from `secrets.env` to pass to the script; local scripts only (v1)."""
    notify: bool = True
    """Send a notification when a run fails or times out (M2)."""

    @field_validator("secrets")
    @classmethod
    def _check_secrets_are_for_local_scripts(
        cls, secrets: list[str], info: ValidationInfo
    ) -> list[str]:
        # Host runs get only RUN_ID, RUN_TRIGGER and PARAM_* (spec §4, ADR 0010): a host
        # script listing secrets would silently run without them.
        run = info.data.get("run")
        if secrets and isinstance(run, RunSpec) and run.target != LOCAL_TARGET:
            msg = (
                f"host scripts cannot use secrets: they are not sent to host {run.target!r}"
                " in this version (only parameters, RUN_ID and RUN_TRIGGER are);"
                f" remove secrets or use run.target {LOCAL_TARGET!r}"
            )
            raise ValueError(msg)
        return secrets

    @field_validator("params")
    @classmethod
    def _check_unique_param_names(cls, params: list[Param]) -> list[Param]:
        names = [param.name for param in params]
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            msg = f"duplicate parameter name(s): {', '.join(duplicates)}"
            raise ValueError(msg)
        return params

    @model_validator(mode="after")
    def _check_scheduled_checkboxes(self) -> "ScriptManifest":
        # Scheduled runs take the defaults, so a required checkbox must be checked by default.
        if self.schedule.cron is None:
            return self
        unchecked = [
            param.name
            for param in self.params
            if isinstance(param, CheckboxParam) and param.required and param.default is not True
        ]
        if unchecked:
            msg = (
                f"required checkbox(es) {', '.join(unchecked)} must have default: true when"
                " schedule.cron is set, because scheduled runs use the defaults"
            )
            raise ValueError(msg)
        return self

    def effective_keep_runs(self, default: int) -> int:
        """Runs to keep: ``keep_runs`` if set, otherwise ``default`` (``KEEP_RUNS_DEFAULT``)."""
        return self.keep_runs if self.keep_runs is not None else default


def _location(loc: tuple[int | str, ...]) -> str:
    # Pydantic puts the union tag into the path of a parameter: params.0.select.options.
    if len(loc) >= 3 and loc[0] == "params" and isinstance(loc[1], int) and loc[2] in _PARAM_TYPES:
        loc = loc[:2] + loc[3:]
    return ".".join(str(part) for part in loc)


def _to_manifest_error(error: ErrorDetails) -> ManifestError:
    message = _MESSAGES.get(error["type"], error["msg"])
    return ManifestError(_location(error["loc"]), message.removeprefix("Value error, "))


def load_manifest(data: object, *, script_dir: Path, host_names: Collection[str]) -> ScriptManifest:
    """Validate parsed ``script.yaml`` data for the script in ``script_dir``.

    ``host_names`` are the configured hosts ``run.target`` may name besides ``local``.
    Checking a local command touches the file system, so call it off the event loop.
    Raises :class:`InvalidManifestError` with field-level errors: the first
    :data:`MAX_REPORTED_ERRORS`, then one error that counts the rest.
    """
    context = ManifestContext(script_dir=script_dir, host_names=frozenset(host_names))
    try:
        return ScriptManifest.model_validate(data, context=context)
    except ValidationError as exc:
        details = exc.errors(include_input=False)
        errors = [_to_manifest_error(error) for error in details[:MAX_REPORTED_ERRORS]]
        if len(details) > MAX_REPORTED_ERRORS:
            errors.append(ManifestError("", f"... and {len(details) - MAX_REPORTED_ERRORS} more"))
        raise InvalidManifestError(errors) from None
