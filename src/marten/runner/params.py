"""Checking run parameters against the manifest and turning them into ``PARAM_*`` values.

Every trigger gets the same checks: :func:`resolve_params` takes typed values (the scheduler,
"run again", webhooks) and :func:`parse_form_params` takes the text of an HTML form (the run
form, the one-time run form). Both report every problem at once as :class:`ParamError`
values, each naming the parameter and an error code, so a form can show them next to its
fields in the user's language.
"""

import math
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum

from marten.manifest.model import (
    CheckboxParam,
    NumberParam,
    Param,
    ScriptManifest,
    SelectParam,
    TextareaParam,
)
from marten.runner.errors import RunStartError

type ParamValue = str | int | float | bool
"""A parameter value as given by a trigger and stored with the run."""

FORM_TRUE = "true"
"""What a checked checkbox sends; an unchecked one sends nothing (or ``false``)."""
FORM_FALSE = "false"

_INTEGER = re.compile(r"[+-]?[0-9]+")
_DECIMAL = re.compile(r"[+-]?(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


class ParamErrorCode(StrEnum):
    """What is wrong with a parameter value."""

    UNKNOWN = "unknown"
    REQUIRED = "required"
    NOT_BOOLEAN = "not_boolean"
    NOT_NUMBER = "not_number"
    NOT_FINITE = "not_finite"
    NOT_TEXT = "not_text"
    NUL_CHARACTER = "nul_character"
    NOT_AN_OPTION = "not_an_option"


_DESCRIPTIONS = {
    ParamErrorCode.REQUIRED: "is required",
    ParamErrorCode.NOT_BOOLEAN: "must be true or false",
    ParamErrorCode.NOT_NUMBER: "must be a number",
    ParamErrorCode.NOT_FINITE: "must be a finite number",
    ParamErrorCode.NOT_TEXT: "must be text",
    ParamErrorCode.NUL_CHARACTER: "must not contain NUL characters",
    ParamErrorCode.NOT_AN_OPTION: "must be one of the options",
}


@dataclass(frozen=True)
class ParamError:
    """One problem with a run request: the parameter's ``name`` and what is wrong."""

    name: str
    code: ParamErrorCode

    def __str__(self) -> str:
        if self.code is ParamErrorCode.UNKNOWN:
            return f"unknown parameter {self.name!r}"
        return f"parameter {self.name!r} {_DESCRIPTIONS[self.code]}"


def _summary(errors: Collection[ParamError]) -> str:
    """One English message for :class:`RunStartError`; unknown names are listed together."""
    unknown = sorted(error.name for error in errors if error.code is ParamErrorCode.UNKNOWN)
    parts = [f"unknown parameter(s): {', '.join(unknown)}"] if unknown else []
    parts += [str(error) for error in errors if error.code is not ParamErrorCode.UNKNOWN]
    return "; ".join(parts)


class InvalidParamsError(RunStartError):
    """Parameter values do not fit the manifest; ``errors`` lists every problem found."""

    def __init__(self, errors: Iterable[ParamError]) -> None:
        self.errors = tuple(errors)
        super().__init__(_summary(self.errors))


def _is_blank(value: ParamValue | None) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _check_value(param: Param, value: ParamValue | None) -> ParamErrorCode | None:
    """What is wrong with ``value`` for ``param``, or ``None`` if it fits.

    ``None`` and blank text mean "no value", which only a required parameter rejects. A
    required checkbox must be checked.
    """
    if isinstance(param, CheckboxParam):
        if value is not None and not isinstance(value, bool):
            return ParamErrorCode.NOT_BOOLEAN
        return ParamErrorCode.REQUIRED if param.required and not value else None
    if _is_blank(value):
        return ParamErrorCode.REQUIRED if param.required else None
    if isinstance(param, NumberParam):
        if isinstance(value, bool) or not isinstance(value, int | float):
            return ParamErrorCode.NOT_NUMBER
        return None if math.isfinite(value) else ParamErrorCode.NOT_FINITE
    if not isinstance(value, str):
        return ParamErrorCode.NOT_TEXT
    if "\0" in value:
        return ParamErrorCode.NUL_CHARACTER
    if isinstance(param, SelectParam) and value not in param.options:
        return ParamErrorCode.NOT_AN_OPTION
    return None


def _resolve(
    manifest: ScriptManifest, given: Mapping[str, ParamValue], skip: Collection[str] = ()
) -> tuple[dict[str, ParamValue], list[ParamError]]:
    """Resolve every parameter except those in ``skip``; return the values and the errors."""
    known = {param.name: param for param in manifest.params}
    errors = [ParamError(name, ParamErrorCode.UNKNOWN) for name in sorted(set(given) - set(known))]
    resolved: dict[str, ParamValue] = {}
    for name, param in known.items():
        if name in skip:
            continue
        value = given.get(name, param.default)
        code = _check_value(param, value)
        if code is not None:
            errors.append(ParamError(name, code))
        elif isinstance(param, CheckboxParam):
            resolved[name] = bool(value)
        elif value is None or _is_blank(value):
            resolved[name] = ""
        else:
            resolved[name] = value
    return resolved, errors


def resolve_params(
    manifest: ScriptManifest, given: Mapping[str, ParamValue]
) -> dict[str, ParamValue]:
    """Return the values a run gets for every parameter of ``manifest``.

    Missing parameters take their default; checkboxes without one are ``False``. Optional
    parameters without a value, or with blank text, become ``""`` (the variable is always
    set). Raises :class:`InvalidParamsError` listing unknown names, wrong types, values
    outside a select's options, infinite numbers, missing required parameters and
    unchecked required checkboxes.
    """
    resolved, errors = _resolve(manifest, given)
    if errors:
        raise InvalidParamsError(errors)
    return resolved


class _FormValueError(Exception):
    def __init__(self, code: ParamErrorCode) -> None:
        super().__init__(code.value)
        self.code = code


def _parse_number(text: str) -> int | float | str:
    """An integer or a decimal number in the ``.`` notation forms send; ``""`` if empty."""
    text = text.strip()
    if not text:
        return ""
    try:
        if _INTEGER.fullmatch(text):
            return int(text)
        if _DECIMAL.fullmatch(text):
            return float(text)
    except ValueError:  # an integer with more digits than Python converts
        pass
    raise _FormValueError(ParamErrorCode.NOT_NUMBER)


def _parse_form_value(param: Param, text: str) -> ParamValue:
    if isinstance(param, CheckboxParam):
        if text not in (FORM_TRUE, FORM_FALSE):
            raise _FormValueError(ParamErrorCode.NOT_BOOLEAN)
        return text == FORM_TRUE
    if isinstance(param, NumberParam):
        return _parse_number(text)
    if isinstance(param, TextareaParam):
        return text.replace("\r\n", "\n")  # browsers send text area lines with CRLF
    return text


def parse_form_params(manifest: ScriptManifest, form: Mapping[str, str]) -> dict[str, ParamValue]:
    """Turn the text of a submitted form into the values a run gets (see :func:`resolve_params`).

    ``form`` maps parameter names to the submitted text. A checkbox is checked when it
    sends ``true`` and unchecked when it sends ``false`` or nothing, as in an HTML form.
    Numbers are integers or decimals written with ``.``; an empty number field has no
    value. Text area line breaks become ``\\n``. Other parameters missing from ``form`` take
    their default. Raises :class:`InvalidParamsError` listing every problem, including
    names that are not parameters.
    """
    given: dict[str, ParamValue] = {}
    errors: list[ParamError] = []
    for param in manifest.params:
        text = form.get(param.name)
        if text is None and isinstance(param, CheckboxParam):
            text = FORM_FALSE
        if text is None:
            continue
        try:
            given[param.name] = _parse_form_value(param, text)
        except _FormValueError as exc:
            errors.append(ParamError(param.name, exc.code))
    known = {param.name for param in manifest.params}
    given.update((name, text) for name, text in form.items() if name not in known)
    resolved, check_errors = _resolve(manifest, given, skip={error.name for error in errors})
    errors += check_errors
    if errors:
        raise InvalidParamsError(errors)
    return resolved


def format_param(value: ParamValue) -> str:
    """The text of a parameter value in ``PARAM_<NAME>``: booleans become ``true``/``false``."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
