"""The run form on the script detail page: one field per manifest parameter (spec §4, §8).

Values are checked by :func:`marten.runner.params.parse_form_params`; this module only maps
between form fields and parameters. Field names carry a prefix, so no parameter name can
clash with other fields of the form such as ``csrf_token``.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from starlette.datastructures import FormData

from marten.manifest.model import CheckboxParam, Param, ScriptManifest
from marten.runner.params import FORM_TRUE, ParamError, ParamErrorCode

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
    codes = {error.name: error.code for error in errors}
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
