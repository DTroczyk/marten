"""Script list (the start page), script detail, its run form and its one-time runs (spec §8).

Both pages poll a fragment of themselves with htmx, so run statuses stay current without
reloading the page. Fragments live under ``/partials`` so they cannot clash with script ids.
"""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from marten.config import Settings
from marten.db.engine import DbSession
from marten.db.models import Run, RunTrigger
from marten.db.queries import latest_runs, recent_runs
from marten.db.types import utcnow
from marten.manifest import ManifestRegistry, ScriptEntry, ScriptManifest
from marten.runner.errors import RunStartError
from marten.runner.params import MAX_VALUE_BYTES, InvalidParamsError, parse_form_params
from marten.runner.service import RunService
from marten.scheduler.service import ScheduleError, ScheduleErrorKind, Scheduler
from marten.web.ids import parse_database_id
from marten.web.one_time_form import (
    DATE_FIELD,
    MAX_YEARS_AHEAD,
    SKIPPED_RUNS_SHOWN,
    TIME_FIELD,
    ScheduleForm,
    WhenErrorCode,
    parse_run_at,
    pending_run,
    skipped_run,
    submitted_text,
)
from marten.web.rendering import render
from marten.web.run_form import (
    FormField,
    FormProblem,
    form_fields,
    form_problems,
    submitted_params,
)
from marten.web.run_history import script_names
from marten.web.urls import url_path

RECENT_RUNS_PER_SCRIPT = 20
"""Runs listed on the script detail page."""


router = APIRouter()


@dataclass(frozen=True)
class ScriptSummary:
    """A script as the list shows it: its manifest state, last run and next scheduled run."""

    entry: ScriptEntry
    last_run: Run | None
    next_run: datetime | None


def summarize(
    entries: Sequence[ScriptEntry],
    last_runs: Mapping[str, Run],
    next_run: Callable[[str], datetime | None],
) -> list[ScriptSummary]:
    """Combine the discovered scripts with their runs, in the registry's order (by id).

    ``next_run`` gives a script's next scheduled run; scripts with an invalid manifest show
    none, as their one-time runs would be skipped.
    """
    return [
        ScriptSummary(
            entry=entry,
            last_run=last_runs.get(entry.id),
            next_run=next_run(entry.id) if entry.valid else None,
        )
        for entry in entries
    ]


def _registry(request: Request) -> ManifestRegistry:
    registry: ManifestRegistry = request.app.state.manifests
    return registry


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


def _scheduler(request: Request) -> Scheduler:
    scheduler: Scheduler = request.app.state.scheduler
    return scheduler


async def _script_summaries(request: Request, session: AsyncSession) -> list[ScriptSummary]:
    last_runs = await latest_runs(session)
    return summarize(_registry(request).entries, last_runs, _scheduler(request).next_run)


@router.get("/", name="home")
async def script_list(request: Request, session: DbSession) -> Response:
    """Every script with its target, last run and next scheduled run."""
    context = {"scripts": await _script_summaries(request, session), "section": "scripts"}
    return render(request, "scripts.html", context)


@router.get("/partials/scripts", name="script_list_fragment")
async def script_list_fragment(request: Request, session: DbSession) -> Response:
    """The script list without the page around it, polled by the list page."""
    context = {"scripts": await _script_summaries(request, session)}
    return render(request, "_script_list.html", context)


async def _runs_context(
    request: Request, session: AsyncSession, script_id: str
) -> dict[str, object]:
    """What ``_runs.html`` needs to show the recent runs of a script and poll for changes.

    Running and queued runs get a "Stop" button, or say they are stopping.
    """
    runs = await recent_runs(session, script_id=script_id, limit=RECENT_RUNS_PER_SCRIPT)
    service: RunService = request.app.state.runs
    return {
        "runs": runs,
        "stop_buttons": True,
        "stopping_ids": {run.id for run in runs if service.is_stopping(run.id)},
        "show_script": False,
        "script_names": script_names(_registry(request).entries),
        "poll_url": url_path(request, "script_runs_fragment", script_id=script_id),
        "older_url": None,
        "newest_url": None,
        "filtered": False,
    }


async def _one_time_context(request: Request, entry: ScriptEntry) -> dict[str, object]:
    """The pending and the latest skipped one-time runs of a script.

    Parameter values of pending runs are masked with the script's current secret values,
    which are read only when a pending run has parameters.
    """
    scheduler = _scheduler(request)
    skipped = await scheduler.skipped_one_time_runs(entry.id, SKIPPED_RUNS_SHOWN)
    pending = await scheduler.pending_one_time_runs(entry.id)
    masker = None
    if any(row.params for row in pending):
        runs: RunService = request.app.state.runs
        masker = await runs.display_masker(entry.id)
    return {
        "pending_runs": [pending_run(row, masker) for row in pending],
        "skipped_runs": [skipped_run(row) for row in skipped],
    }


async def _detail_page(
    request: Request,
    session: AsyncSession,
    entry: ScriptEntry,
    *,
    fields: list[FormField] | None = None,
    problems: list[FormProblem] | None = None,
    schedule: ScheduleForm | None = None,
    cancel_failed: bool = False,
    status_code: int = 200,
) -> Response:
    """Render the script detail page.

    The run form shows ``fields`` and the one-time run form ``schedule``, by default the
    manifest defaults; ``problems`` are shown above the run form.
    """
    settings = _settings(request)
    manifest = entry.manifest
    defaults = form_fields(manifest) if manifest is not None else []
    context = {
        "entry": entry,
        "name": manifest.name if manifest else entry.id,
        "next_run": _scheduler(request).next_run(entry.id) if entry.valid else None,
        "timezone": settings.tz,
        "section": "scripts",
        "fields": fields if fields is not None else defaults,
        "problems": problems or [],
        "schedule": schedule if schedule is not None else ScheduleForm(fields=defaults),
        "cancel_failed": cancel_failed,
        "max_value_kib": MAX_VALUE_BYTES // 1024,
        "max_years_ahead": MAX_YEARS_AHEAD,
        **await _one_time_context(request, entry),
        **await _runs_context(request, session, entry.id),
    }
    return render(request, "script.html", context, status_code=status_code)


@router.get("/scripts/{script_id}", name="script_detail")
async def script_detail(request: Request, script_id: str, session: DbSession) -> Response:
    """Description, target, schedule, run forms, one-time runs and recent runs of a script,
    or its manifest errors."""
    entry = _registry(request).get(script_id)
    if entry is None:
        return render(request, "not_found.html", status_code=404)
    return await _detail_page(request, session, entry)


@router.post("/scripts/{script_id}/run", name="script_run")
async def start_manual_run(request: Request, script_id: str, session: DbSession) -> Response:
    """Start a manual run with the submitted parameters and go to its page (303).

    A run that the concurrency policy skips is shown too: its page explains why. Invalid
    values show the form again with the submitted values and an error next to each field
    (422), and problems without a field above the form; a run that cannot start shows the
    reason above the form (409).
    """
    entry = _registry(request).get(script_id)
    if entry is None:
        return render(request, "not_found.html", status_code=404)
    manifest = entry.manifest
    if manifest is None:
        return await _detail_page(request, session, entry, status_code=409)
    submitted = submitted_params(await request.form())
    runs: RunService = request.app.state.runs
    try:
        params = parse_form_params(manifest, submitted)
        run_id = await runs.start_run(script_id, RunTrigger.MANUAL, params)
    except InvalidParamsError as exc:
        fields = form_fields(manifest, submitted, exc.errors)
        problems = form_problems(exc, fields)
        return await _detail_page(
            request, session, entry, fields=fields, problems=problems, status_code=422
        )
    except RunStartError as exc:
        fields = form_fields(manifest, submitted)
        problems = form_problems(exc, fields)
        return await _detail_page(
            request, session, entry, fields=fields, problems=problems, status_code=409
        )
    return RedirectResponse(url_path(request, "run_detail", run_id=run_id), status_code=303)


async def _create_one_time_run(
    request: Request, manifest: ScriptManifest, script_id: str
) -> ScheduleForm | ScheduleErrorKind | None:
    """Check the submitted one-time run form and schedule the run.

    Returns ``None`` once scheduled, the form with its errors, or the kind of a
    :class:`ScheduleError` that concerns the script rather than a field.
    """
    form = await request.form()
    submitted = submitted_params(form)
    date_text = submitted_text(form, DATE_FIELD)
    time_text = submitted_text(form, TIME_FIELD)
    timezone = _settings(request).timezone
    today = utcnow().astimezone(timezone).date()
    run_at = parse_run_at(date_text, time_text, timezone, today)
    time_error = run_at.time_error
    fields = form_fields(manifest, submitted)
    problems: list[FormProblem] = []
    try:
        params = parse_form_params(manifest, submitted)
        if run_at.value is not None:
            await _scheduler(request).create_one_time_run(script_id, run_at.value, params)
            return None
    except InvalidParamsError as exc:
        fields = form_fields(manifest, submitted, exc.errors)
        problems = form_problems(exc, fields)
    except ScheduleError as exc:
        if exc.kind is not ScheduleErrorKind.PAST_TIME:
            return exc.kind
        time_error = WhenErrorCode.PAST
    return ScheduleForm(fields, date_text, time_text, run_at.date_error, time_error, problems)


@router.post("/scripts/{script_id}/one-time-runs", name="one_time_run_create")
async def schedule_one_time_run(request: Request, script_id: str, session: DbSession) -> Response:
    """Schedule a one-time run at the submitted date and time (in ``TZ``) with the submitted
    parameters, then go back to the script (303).

    Invalid input shows the form again with an error next to each field (422); a script
    whose manifest is invalid cannot be scheduled (409).
    """
    entry = _registry(request).get(script_id)
    if entry is None:
        return render(request, "not_found.html", status_code=404)
    manifest = entry.manifest
    if manifest is None:
        return await _detail_page(request, session, entry, status_code=409)
    result = await _create_one_time_run(request, manifest, script_id)
    if result is None:
        detail = url_path(request, "script_detail", script_id=script_id)
        return RedirectResponse(detail, status_code=303)
    if result is ScheduleErrorKind.UNKNOWN_SCRIPT:
        return render(request, "not_found.html", status_code=404)
    if isinstance(result, ScheduleErrorKind):
        # INVALID_MANIFEST: the manifest became invalid while the form was checked
        # (NAIVE_TIME cannot happen: parsed times are always timezone-aware).
        return await _detail_page(request, session, entry, status_code=409)
    return await _detail_page(request, session, entry, schedule=result, status_code=422)


@router.post(
    "/scripts/{script_id}/one-time-runs/{scheduled_run_id}/cancel", name="one_time_run_cancel"
)
async def cancel_one_time_run(
    request: Request, script_id: str, scheduled_run_id: str, session: DbSession
) -> Response:
    """Cancel a pending one-time run of the script and go back to it (303).

    A run that has already started, was cancelled or skipped, belongs to another script
    or does not exist (including ids that are not database ids) shows the page with a
    message (409).
    """
    entry = _registry(request).get(script_id)
    if entry is None:
        return render(request, "not_found.html", status_code=404)
    run_id = parse_database_id(scheduled_run_id)
    if run_id is not None and await _scheduler(request).cancel_one_time_run(script_id, run_id):
        detail = url_path(request, "script_detail", script_id=script_id)
        return RedirectResponse(detail, status_code=303)
    return await _detail_page(request, session, entry, cancel_failed=True, status_code=409)


@router.get("/partials/scripts/{script_id}/runs", name="script_runs_fragment")
async def script_runs_fragment(request: Request, script_id: str, session: DbSession) -> Response:
    """The recent runs of a script without the page around it, polled by the detail page.

    When the script has gone, htmx is sent to the script list (``HX-Redirect``) instead of
    polling a 404 forever; other clients get a plain 404.
    """
    if _registry(request).get(script_id) is None:
        if request.headers.get("hx-request") == "true":
            return Response(status_code=404, headers={"HX-Redirect": url_path(request, "home")})
        return render(request, "not_found.html", status_code=404)
    return render(request, "_runs.html", await _runs_context(request, session, script_id))
