"""Filters and pages of the run list, and run parameters as the run page shows them.

The run list is filtered by script and status through query parameters, so filters work
without JavaScript and survive a reload. Pages are keyed by run id (``before``): a page
shows the newest runs older than the given id. Values that do not fit (an unknown script
or status, a ``before`` that is not a positive id) are ignored, never an error.
"""

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from marten.db.models import RunStatus
from marten.manifest import ScriptEntry
from marten.masking import Masker
from marten.runner.params import format_param
from marten.web.ids import parse_database_id


@dataclass(frozen=True)
class RunFilters:
    """What the run list shows: runs of ``script`` with ``status``, older than ``before``."""

    script: str | None = None
    status: RunStatus | None = None
    before: int | None = None

    @property
    def active(self) -> bool:
        """Whether a script or status filter is set."""
        return self.script is not None or self.status is not None

    def query(self, *, before: int | None = None) -> dict[str, str]:
        """Query parameters of the list with these filters, at page ``before``."""
        params: dict[str, str] = {}
        if self.script is not None:
            params["script"] = self.script
        if self.status is not None:
            params["status"] = self.status.value
        if before is not None:
            params["before"] = str(before)
        return params


def parse_run_filters(query: Mapping[str, str], scripts: Collection[str]) -> RunFilters:
    """Read the filters from the query parameters ``script``, ``status`` and ``before``.

    ``scripts`` are the script ids that can be chosen; any other script, a status that does
    not exist and a ``before`` that is not a positive run id are ignored.
    """
    script = query.get("script", "")
    status = query.get("status", "")
    return RunFilters(
        script=script if script in scripts else None,
        status=RunStatus(status) if status in set(RunStatus) else None,
        before=parse_database_id(query.get("before", "")),
    )


@dataclass(frozen=True)
class ShownParam:
    """A stored parameter value as the run page shows it, with secret values masked."""

    name: str
    text: str


def shown_params(params: Mapping[str, Any], masker: Masker) -> list[ShownParam]:
    """The parameters of a run in stored order, as ``PARAM_*`` text with secrets masked."""
    shown = []
    for name, value in params.items():
        text = format_param(value) if isinstance(value, str | int | float | bool) else str(value)
        shown.append(ShownParam(name, masker.mask(text)))
    return shown


def script_names(entries: Iterable[ScriptEntry]) -> dict[str, str]:
    """The name of every script with a valid manifest, by id; pages show the others by id."""
    return {entry.id: entry.manifest.name for entry in entries if entry.manifest is not None}
