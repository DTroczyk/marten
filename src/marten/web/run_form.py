"""The run form on the script detail page: one field per manifest parameter (spec §4, §8).

Values are checked by :func:`marten.runner.params.parse_form_params`; this module only maps
between form fields and parameters, and turns start errors into problems the template
explains in the user's language. Field names carry a prefix, so no parameter name can
clash with other fields of the form such as ``csrf_token``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from starlette.datastructures import FormData

from marten.manifest.model import CheckboxParam, Param, ScriptManifest
from marten.runner.errors import (
    ReservedSecretNamesError,
    RunStartError,
    ShuttingDownError,
    UnmaskableSecretsError,
    UnsupportedTargetError,
)
from marten.runner.params import (
    FORM_TRUE,
    MAX_TOTAL_BYTES,
    InvalidParamsError,
    ParamError,
    ParamErrorCode,
)
from marten.runner.secrets import MissingSecretsError

FIELD_PREFIX = "param."
"""Form field of a parameter: ``param.<name>``."""


@dataclass(frozen=True)
class FormField:
    """A parameter as the form shows it: its current value and what is wrong with it."""

    param: Param
    value: str
    """The text shown in a text, number or select field."""
    checked: bool
    """Whether a checkbox is ticked."""
    error: ParamErrorCode | None = None


@dataclass(frozen=True)
class FormProblem:
    """A problem shown above the form; the template words each ``kind`` in the user's language.

    ``subject`` names what it concerns (secret or parameter names, a target), ``number``
    is a limit, ``detail`` the runner's English message for problems without a kind of
    their own (``other``).
    """

    kind: str
    subject: str = ""
    number: int = 0
    detail: str = ""


def submitted_params(form: FormData) -> dict[str, str]:
    """The submitted text of every parameter field, by parameter name.

    Fields without the prefix (the CSRF token) and file uploads are left out.
    """
    return {
        name.removeprefix(FIELD_PREFIX): value
        for name, value in form.items()
        if name.startswith(FIELD_PREFIX) and isinstance(value, str)
    }


def _default_text(param: Param) -> str:
    if param.default is None or isinstance(param, CheckboxParam):
        return ""
    return str(param.default)


def form_fields(
    manifest: ScriptManifest,
    submitted: Mapping[str, str] | None = None,
    errors: Sequence[ParamError] = (),
) -> list[FormField]:
    """The fields of the run form: manifest defaults, or the ``submitted`` values and errors.

    When a form comes back with errors, an absent checkbox was unchecked.
    """
    codes = {error.name: error.code for error in errors if error.name is not None}
    fields = []
    for param in manifest.params:
        if submitted is None:
            value = _default_text(param)
            checked = isinstance(param, CheckboxParam) and bool(param.default)
        else:
            value = submitted.get(param.name, "")
            checked = value == FORM_TRUE
        fields.append(FormField(param, value, checked, codes.get(param.name)))
    return fields


def _start_problem(exc: RunStartError) -> FormProblem:
    if isinstance(exc, MissingSecretsError):
        return FormProblem("missing_secrets", ", ".join(exc.names))
    if isinstance(exc, UnmaskableSecretsError):
        return FormProblem("unmaskable_secrets", ", ".join(exc.names), exc.min_length)
    if isinstance(exc, ReservedSecretNamesError):
        return FormProblem("reserved_secrets", ", ".join(exc.names))
    if isinstance(exc, UnsupportedTargetError):
        return FormProblem("unsupported_target", exc.target)
    if isinstance(exc, ShuttingDownError):
        return FormProblem("shutting_down")
    return FormProblem("other", detail=str(exc))


def form_problems(exc: RunStartError, fields: Sequence[FormField]) -> list[FormProblem]:
    """What to show above the form for ``exc``; errors shown next to a field are left out.

    Parameter errors without a field are names the form sent that the script does not have
    (its script.yaml changed) and values that are too long together.
    """
    if not isinstance(exc, InvalidParamsError):
        return [_start_problem(exc)]
    names = {field.param.name for field in fields}
    unknown = sorted(
        error.name for error in exc.errors if error.name is not None and error.name not in names
    )
    problems = [FormProblem("unknown_params", ", ".join(unknown))] if unknown else []
    if any(error.code is ParamErrorCode.TOTAL_TOO_LONG for error in exc.errors):
        problems.append(FormProblem("params_too_long", number=MAX_TOTAL_BYTES // 1024))
    return problems
