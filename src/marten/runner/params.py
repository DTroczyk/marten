"""Checking run parameters against the manifest and turning them into ``PARAM_*`` values.

The run form (M1-05) validates input for the user; this is the runner's own minimal check,
so every trigger (form, schedule, webhook) gets the same guarantees.
"""

from collections.abc import Mapping

from marten.manifest.model import (
    CheckboxParam,
    NumberParam,
    Param,
    ScriptManifest,
    SelectParam,
)
from marten.runner.errors import RunStartError

type ParamValue = str | int | float | bool
"""A parameter value as given by a trigger and stored with the run."""


def _check_value(param: Param, value: ParamValue) -> None:
    """Raise :class:`RunStartError` if ``value`` does not fit the parameter's type."""
    if isinstance(param, CheckboxParam):
        if not isinstance(value, bool):
            msg = f"parameter {param.name!r} must be true or false"
            raise RunStartError(msg)
        return
    if isinstance(param, NumberParam):
        if isinstance(value, bool) or not isinstance(value, int | float):
            msg = f"parameter {param.name!r} must be a number"
            raise RunStartError(msg)
        return
    if not isinstance(value, str):
        msg = f"parameter {param.name!r} must be text"
        raise RunStartError(msg)
    if "\0" in value:
        msg = f"parameter {param.name!r} must not contain NUL characters"
        raise RunStartError(msg)
    if isinstance(param, SelectParam) and value not in param.options:
        msg = f"parameter {param.name!r} must be one of the options"
        raise RunStartError(msg)


def resolve_params(
    manifest: ScriptManifest, given: Mapping[str, ParamValue]
) -> dict[str, ParamValue]:
    """Return the values a run gets for every parameter of ``manifest``.

    Missing parameters take their default; checkboxes without one are ``False``. Raises
    :class:`RunStartError` for unknown names, wrong types, values outside a select's options
    and missing required parameters. Other optional parameters without a value become
    ``""`` (the variable is always set).
    """
    known = {param.name: param for param in manifest.params}
    unknown = sorted(set(given) - set(known))
    if unknown:
        msg = f"unknown parameter(s): {', '.join(unknown)}"
        raise RunStartError(msg)
    resolved: dict[str, ParamValue] = {}
    for name, param in known.items():
        value = given.get(name, param.default)
        if value is None:
            if param.required:
                msg = f"parameter {name!r} is required"
                raise RunStartError(msg)
            resolved[name] = False if isinstance(param, CheckboxParam) else ""
            continue
        _check_value(param, value)
        resolved[name] = value
    return resolved


def format_param(value: ParamValue) -> str:
    """The text of a parameter value in ``PARAM_<NAME>``: booleans become ``true``/``false``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
