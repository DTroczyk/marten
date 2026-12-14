"""The environment a local script starts with (spec §4 "Environment passed to scripts").

Scripts get a fresh environment: a small allowlist inherited from the app, the variables
Marten sets for the run and the secrets listed in the manifest. Nothing else of the app's
environment (``APP_SECRET_KEY``, ``SEQ_API_KEY``, ...) reaches a script.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from marten.config import INHERITED_SCRIPT_VARIABLES
from marten.runner.errors import RunStartError
from marten.runner.params import ParamValue, format_param

UV_CACHE_FOLDER = "uv-cache"
"""Folder in ``DATA_DIR`` where ``uv`` caches script dependencies."""

RESERVED_VARIABLES = frozenset({"TZ", "UV_CACHE_DIR", "UV_PYTHON_DOWNLOADS"})
RESERVED_PREFIXES = ("RUN_", "PARAM_")
"""Variables Marten sets for a run; secrets cannot use these names."""


def check_secret_names(names: Iterable[str]) -> None:
    """Raise :class:`RunStartError` naming secrets that would replace Marten's variables."""
    clashes = sorted(
        name for name in names if name in RESERVED_VARIABLES or name.startswith(RESERVED_PREFIXES)
    )
    if clashes:
        msg = (
            f"secret(s) {', '.join(clashes)} clash with variables set by Marten "
            "(TZ, UV_CACHE_DIR, UV_PYTHON_DOWNLOADS, RUN_*, PARAM_*); rename them"
        )
        raise RunStartError(msg)


@dataclass(frozen=True)
class RunContext:
    """What a run's environment depends on besides its secrets."""

    run_id: int
    trigger: str
    params: Mapping[str, ParamValue]
    output_dir: Path | None
    """``RUN_OUTPUT_DIR``; ``None`` for runs that have no local output folder."""


def param_variable(name: str) -> str:
    """The variable that carries parameter ``name``: ``PARAM_`` and the name uppercased."""
    return f"PARAM_{name.upper()}"


def build_environment(
    context: RunContext,
    *,
    inherited: Mapping[str, str],
    timezone: str,
    data_dir: Path,
    secrets: Mapping[str, str],
) -> dict[str, str]:
    """The complete environment of a local run.

    Only :data:`~marten.config.INHERITED_SCRIPT_VARIABLES` are taken from ``inherited``.
    Secrets may replace inherited values; check their names with :func:`check_secret_names`
    first, so they cannot replace the variables Marten sets.
    """
    own: dict[str, str] = {
        "TZ": timezone,
        "UV_CACHE_DIR": str(data_dir / UV_CACHE_FOLDER),
        # Scripts use the Python in the image; uv never downloads one.
        "UV_PYTHON_DOWNLOADS": "never",
        "RUN_ID": str(context.run_id),
        "RUN_TRIGGER": context.trigger,
    }
    if context.output_dir is not None:
        own["RUN_OUTPUT_DIR"] = str(context.output_dir)
    for name, value in context.params.items():
        own[param_variable(name)] = format_param(value)
    environment = {
        name: inherited[name] for name in INHERITED_SCRIPT_VARIABLES if name in inherited
    }
    environment.update(secrets)
    environment.update(own)
    return environment
