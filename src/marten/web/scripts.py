"""Script list (the start page), script detail and its run form (spec §8).

Both pages poll a fragment of themselves with htmx, so run statuses stay current without
reloading the page. Fragments live under ``/partials`` so they cannot clash with script ids.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from fastapi import APIRouter, Request
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import RedirectResponse, Response

from marten.config import Settings
from marten.db.engine import DbSession
from marten.db.models import Run, RunTrigger
from marten.db.queries import latest_runs, next_one_time_runs, recent_runs
from marten.db.types import utcnow
from marten.manifest import ManifestRegistry, ScriptEntry
from marten.runner.errors import RunStartError
from marten.runner.params import InvalidParamsError, parse_form_params
from marten.runner.service import RunService
from marten.scheduler.cron import next_fire_time
from marten.web.rendering import render
from marten.web.run_form import FormField, form_fields, submitted_params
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


def next_scheduled_run(
    entry: ScriptEntry, settings: Settings, now: datetime, one_time: datetime | None
) -> datetime | None:
    """The earlier of the next cron fire time and the next pending one-time run (UTC).

    Scripts with an invalid manifest are never scheduled.
    """
    if entry.manifest is None:
        return None
    candidates = [one_time] if one_time is not None else []
    cron = entry.manifest.schedule.cron
    if cron is not None:
        fire_time = next_fire_time(cron, settings.timezone, now)
        if fire_time is not None:
            candidates.append(fire_time)
    return min(candidates, default=None)


def summarize(
    entries: Sequence[ScriptEntry],
    settings: Settings,
    now: datetime,
    last_runs: Mapping[str, Run],
    one_time_runs: Mapping[str, datetime],
) -> list[ScriptSummary]:
    """Combine the discovered scripts with their runs, in the registry's order (by id)."""
    return [
        ScriptSummary(
            entry=entry,
            last_run=last_runs.get(entry.id),
            next_run=next_scheduled_run(entry, settings, now, one_time_runs.get(entry.id)),
        )
        for entry in entries
    ]


def _registry(request: Request) -> ManifestRegistry:
    registry: ManifestRegistry = request.app.state.manifests
    return registry


def _settings(request: Request) -> Settings:
    settings: Settings = request.app.state.settings
    return settings


async def _script_summaries(request: Request, session: AsyncSession) -> list[ScriptSummary]:
    now = utcnow()
    last_runs = await latest_runs(session)
    one_time_runs = await next_one_time_runs(session, now)
    entries = _registry(request).entries
    return summarize(entries, _settings(request), now, last_runs, one_time_runs)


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
    """What ``_runs.html`` needs to show the recent runs of a script and poll for changes."""
    return {
        "runs": await recent_runs(session, script_id=script_id, limit=RECENT_RUNS_PER_SCRIPT),
        "show_script": False,
        "poll_url": url_path(request, "script_runs_fragment", script_id=script_id),
    }


async def _detail_page(
    request: Request,
    session: AsyncSession,
    entry: ScriptEntry,
    *,
    fields: list[FormField] | None = None,
    start_error: str | None = None,
    status_code: int = 200,
) -> Response:
    """Render the script detail page; the run form shows ``fields``, by default the
    manifest defaults, and ``start_error`` above them."""
    settings = _settings(request)
    now = utcnow()
    one_time = (await next_one_time_runs(session, now, script_id=entry.id)).get(entry.id)
    if fields is None:
        fields = form_fields(entry.manifest) if entry.manifest is not None else []
    context = {
        "entry": entry,
        "name": entry.manifest.name if entry.manifest else entry.id,
        "next_run": next_scheduled_run(entry, settings, now, one_time),
        "timezone": settings.tz,
        "section": "scripts",
        "fields": fields,
        "start_error": start_error,
        **await _runs_context(request, session, entry.id),
    }
    return render(request, "script.html", context, status_code=status_code)


@router.get("/scripts/{script_id}", name="script_detail")
async def script_detail(request: Request, script_id: str, session: DbSession) -> Response:
    """Description, target, schedule, run form and recent runs of a script, or its manifest
    errors."""
    entry = _registry(request).get(script_id)
    if entry is None:
        return render(request, "not_found.html", status_code=404)
    return await _detail_page(request, session, entry)


@router.post("/scripts/{script_id}/run", name="script_run")
async def start_manual_run(request: Request, script_id: str, session: DbSession) -> Response:
    """Start a manual run with the submitted parameters and go to its page (303).

    A run that the concurrency policy skips is shown too: its page explains why. Invalid
    values show the form again with the submitted values and an error next to each field
    (422); a run that cannot start shows the reason above the form (409).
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
        names = {field.param.name for field in fields}
        # Errors without a field mean the manifest changed while the run was being started.
        unshown = any(error.name not in names for error in exc.errors)
        return await _detail_page(
            request,
            session,
            entry,
            fields=fields,
            start_error=str(exc) if unshown else None,
            status_code=422,
        )
    except RunStartError as exc:
        fields = form_fields(manifest, submitted)
        return await _detail_page(
            request, session, entry, fields=fields, start_error=str(exc), status_code=409
        )
    return RedirectResponse(url_path(request, "run_detail", run_id=run_id), status_code=303)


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
