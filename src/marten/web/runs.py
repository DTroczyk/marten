"""Run history, run detail page, "run again" and the live log stream (spec §8).

The run list shows the newest runs, filtered by script and status through query
parameters (:mod:`marten.web.run_history`), and polls itself with htmx keeping its filters.

While a run is active the page loads ``static/js/run-log.js``, which follows the log through
Server-Sent Events and reloads the page when the run ends; finished runs show the whole log.
Running and queued runs can be stopped from their page (ADR 0011).
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Mapping, Sequence
from contextlib import aclosing
from urllib.parse import urlencode

from fastapi import APIRouter, HTTPException, Request
from markupsafe import Markup
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import RedirectResponse, Response, StreamingResponse

from marten.config import Settings
from marten.db.engine import DbSession
from marten.db.models import UNFINISHED_STATUSES, Run, RunStatus, RunTrigger
from marten.db.queries import DEFAULT_RECENT_RUNS, recent_runs, run_script_ids
from marten.logs.live import KEEPALIVE, LogItem, follow_log
from marten.logs.outputs import MAX_LISTED_FILES, OutputListing, list_output_files
from marten.logs.paths import log_path
from marten.logs.writer import load_log
from marten.manifest import ManifestRegistry
from marten.manifest.model import LOCAL_TARGET
from marten.runner.errors import RunStartError
from marten.runner.output import StreamEnd
from marten.runner.params import (
    MAX_TOTAL_BYTES,
    MAX_VALUE_BYTES,
    InvalidParamsError,
    ParamError,
)
from marten.runner.service import RunService, StopResult
from marten.web.i18n import Localization, request_localization
from marten.web.ids import parse_database_id
from marten.web.rendering import render
from marten.web.run_form import FormProblem, form_problems
from marten.web.run_history import (
    RunFilters,
    ShownParam,
    parse_run_filters,
    script_names,
    shown_params,
)
from marten.web.run_log import log_html, log_lines_json
from marten.web.sse import KEEPALIVE_COMMENT, sse_event
from marten.web.urls import url_path

RUNS_PER_PAGE = DEFAULT_RECENT_RUNS
"""Runs on one page of the run list."""

router = APIRouter()

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
"""No caching, and no response buffering by nginx-style reverse proxies."""


def _registry(request: Request) -> ManifestRegistry:
    registry: ManifestRegistry = request.app.state.manifests
    return registry


def _run_service(request: Request) -> RunService:
    runs: RunService = request.app.state.runs
    return runs


def _with_query(path: str, params: Mapping[str, str]) -> str:
    return f"{path}?{urlencode(params)}" if params else path


async def _filters(request: Request, session: AsyncSession) -> tuple[RunFilters, list[str]]:
    """The filters of the request and the scripts that can be chosen: every discovered
    script and every script that has runs, by name."""
    entries = _registry(request).entries
    names = script_names(entries)
    ids = {entry.id for entry in entries}.union(await run_script_ids(session))

    def by_name(script: str) -> tuple[str, str]:
        name: str = names.get(script) or script
        return name.casefold(), script

    scripts = sorted(ids, key=by_name)
    return parse_run_filters(request.query_params, scripts), scripts


async def _runs_context(
    request: Request, session: AsyncSession, filters: RunFilters
) -> dict[str, object]:
    """What ``_runs.html`` needs to show a page of filtered runs and poll for changes."""
    runs = list(
        await recent_runs(
            session,
            script_id=filters.script,
            status=filters.status,
            before_id=filters.before,
            limit=RUNS_PER_PAGE + 1,
        )
    )
    older = runs[RUNS_PER_PAGE - 1].id if len(runs) > RUNS_PER_PAGE else None
    list_path = url_path(request, "run_list")
    fragment_path = url_path(request, "run_list_fragment")
    return {
        "runs": runs[:RUNS_PER_PAGE],
        "show_script": True,
        "script_names": script_names(_registry(request).entries),
        "poll_url": _with_query(fragment_path, filters.query(before=filters.before)),
        "older_url": _with_query(list_path, filters.query(before=older)) if older else None,
        "newest_url": _with_query(list_path, filters.query()) if filters.before else None,
        "filtered": filters.active or filters.before is not None,
        "stop_buttons": False,
        "stopping_ids": frozenset[int](),
    }


@router.get("/runs", name="run_list")
async def run_list(request: Request, session: DbSession) -> Response:
    """Runs of all scripts, newest first, filtered by script and status, a page at a time."""
    filters, scripts = await _filters(request, session)
    context = {
        "section": "runs",
        "filters": filters,
        "scripts": scripts,
        "statuses": list(RunStatus),
        **await _runs_context(request, session, filters),
    }
    return render(request, "runs.html", context)


@router.get("/partials/runs", name="run_list_fragment")
async def run_list_fragment(request: Request, session: DbSession) -> Response:
    """The run list without the page around it, polled by the run list page."""
    filters, _ = await _filters(request, session)
    return render(request, "_runs.html", await _runs_context(request, session, filters))


async def _load_run(request: Request, run_id: int) -> Run | None:
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    async with sessionmaker() as session:
        return await session.get(Run, run_id)


async def find_run(request: Request, run_id: str) -> Run | None:
    """The run whose id is the URL text ``run_id``; ``None`` also for text that is no id."""
    parsed = parse_database_id(run_id)
    return await _load_run(request, parsed) if parsed is not None else None


async def _run_page(
    request: Request,
    run: Run,
    *,
    param_errors: Sequence[ParamError] = (),
    problems: Sequence[FormProblem] = (),
    stop_refused: bool = False,
    status_code: int = 200,
) -> Response:
    """Render the run page; ``param_errors`` (stored values that no longer fit the manifest)
    and ``problems`` (other start errors) explain why "run again" started no run, and
    ``stop_refused`` that the run was not stopped because the app is shutting down.

    An active run that is running or queued has a "Stop" button, or says it is stopping
    once a stop was requested.

    Instead of the "run again" button the page explains why a script that is gone or has an
    invalid manifest cannot run. Parameter values are shown only when the script's current
    secrets can be masked in them.
    Local runs list their output files.
    """
    runs = _run_service(request)
    # A refused stop is the answer to a POST: it must not follow the log and reload itself.
    live = not stop_refused and runs.live_log(run.id) is not None
    stopping = live and runs.is_stopping(run.id)
    log_text: str | None = ""
    if not live:
        settings: Settings = request.app.state.settings
        path = log_path(settings.data_dir, run.script_id, run.id)
        log_text = await asyncio.to_thread(load_log, path)
    log_rows = Markup()
    if log_text:
        lines = log_text.removesuffix("\n").split("\n")
        log_rows = await asyncio.to_thread(log_html, lines, request_localization(request))
    params: list[ShownParam] | None = []
    if run.params:
        masker = await runs.display_masker(run.script_id)
        params = shown_params(run.params, masker) if masker is not None else None
    outputs = await _output_listing(request, run)
    entry = _registry(request).get(run.script_id)
    context = {
        "run": run,
        "live": live,
        "can_stop": live
        and not stopping
        and not stop_refused
        and run.status in UNFINISHED_STATUSES,
        "stopping": stopping,
        "stop_refused": stop_refused,
        "log_text": log_text,
        "log_rows": log_rows,
        "script_name": entry.manifest.name if entry and entry.manifest else run.script_id,
        "section": "runs",
        "params": params,
        "outputs": outputs,
        "max_listed_files": MAX_LISTED_FILES,
        "can_rerun": entry is not None and entry.valid,
        "script_known": entry is not None,
        "param_errors": list(param_errors),
        "problems": list(problems),
        "max_value_kib": MAX_VALUE_BYTES // 1024,
        "max_total_kib": MAX_TOTAL_BYTES // 1024,
    }
    return render(request, "run.html", context, status_code=status_code)


async def _output_listing(request: Request, run: Run) -> OutputListing | None:
    """The output files of a local run that was not skipped; ``None`` for other runs."""
    if run.target != LOCAL_TARGET or run.status is RunStatus.SKIPPED:
        return None
    settings: Settings = request.app.state.settings
    return await asyncio.to_thread(list_output_files, settings.data_dir, run.script_id, run.id)


@router.get("/runs/{run_id}", name="run_detail")
async def run_detail(request: Request, run_id: str) -> Response:
    """Status, trigger, target, parameters, timings and exit code of a run, with its log
    (live while active) and a button to run it again."""
    run = await find_run(request, run_id)
    if run is None:
        return render(request, "not_found.html", status_code=404)
    return await _run_page(request, run)


@router.post("/runs/{run_id}/rerun", name="run_rerun")
async def rerun(request: Request, run_id: str) -> Response:
    """Start a manual run of the same script with the run's parameters and go to it (303).

    The stored values are checked against the script's current manifest like any other run
    request. When the script is gone or its manifest is invalid (409), the values no longer
    fit (422) or the run cannot start (409), the run page explains why and nothing starts.
    """
    run = await find_run(request, run_id)
    if run is None:
        return render(request, "not_found.html", status_code=404)
    entry = _registry(request).get(run.script_id)
    if entry is None or not entry.valid:
        # The page explains why the script cannot run instead of showing the button.
        return await _run_page(request, run, status_code=409)
    try:
        new_id = await _run_service(request).start_run(run.script_id, RunTrigger.MANUAL, run.params)
    except InvalidParamsError as exc:
        return await _run_page(request, run, param_errors=exc.errors, status_code=422)
    except RunStartError as exc:
        return await _run_page(request, run, problems=form_problems(exc, []), status_code=409)
    return RedirectResponse(url_path(request, "run_detail", run_id=new_id), status_code=303)


HTMX_STOP_STATUS = {
    StopResult.STOPPING: 204,
    StopResult.NOT_ACTIVE: 409,
    StopResult.SHUTTING_DOWN: 503,
}
"""The status of the answer to a stop request from htmx, which also reloads the page."""


@router.post("/runs/{run_id}/stop", name="run_stop")
async def stop(request: Request, run_id: str) -> Response:
    """Stop a running run or take a queued run out of the queue (ADR 0011).

    A form posted by the browser goes back to the run page (303), which shows the run
    stopping or, when it was no longer active, how it ended. During shutdown nothing is
    stopped and the run page says so (503). htmx gets an empty answer that reloads the
    current page (``HX-Refresh``): 204 when the run is stopping, 409 when it was no longer
    active, 503 during shutdown and 404 for an unknown run.
    """
    htmx = request.headers.get("hx-request") == "true"
    run = await find_run(request, run_id)
    if run is None:
        if htmx:
            return _htmx_refresh(404)
        return render(request, "not_found.html", status_code=404)
    result = await _run_service(request).stop_run(run.id)
    if htmx:
        return _htmx_refresh(HTMX_STOP_STATUS[result])
    if result is StopResult.SHUTTING_DOWN:
        return await _run_page(request, run, stop_refused=True, status_code=503)
    return RedirectResponse(url_path(request, "run_detail", run_id=run.id), status_code=303)


def _htmx_refresh(status_code: int) -> Response:
    """An empty answer that makes htmx reload the page, whatever the status."""
    return Response(status_code=status_code, headers={"HX-Refresh": "true"})


@router.get("/runs/{run_id}/log/stream", name="run_log_stream")
async def run_log_stream(request: Request, run_id: str) -> Response:
    """The run's log as Server-Sent Events: ``log`` events, then ``end`` with the status.

    ``log`` carries new lines of the log file as a JSON list of ``[time, at, stderr, text]``
    (:func:`~marten.web.run_log.log_lines_json`); ``end`` is sent when the run has ended. When the
    reader falls behind the stream closes without ``end``, and the browser reconnects and
    receives the whole log again. The same happens when the server starts shutting down,
    so that open streams do not hold up the shutdown.
    """
    run = await find_run(request, run_id)
    if run is None:
        raise HTTPException(status_code=404)
    settings: Settings = request.app.state.settings
    runs = _run_service(request)
    items = follow_log(
        log_path(settings.data_dir, run.script_id, run.id),
        runs.live_log(run.id),
        stop=request.app.state.shutting_down,
    )
    return StreamingResponse(
        _log_events(request, run.id, items, request_localization(request)),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


async def _log_events(
    request: Request, run_id: int, items: AsyncGenerator[LogItem], localization: Localization
) -> AsyncIterator[str]:
    """Encode the items of :func:`follow_log` as SSE; ``end`` carries the final status.

    Closing this generator (the client went away) closes ``items``, which unsubscribes.
    """
    async with aclosing(items):
        async for item in items:
            if item is KEEPALIVE:
                yield KEEPALIVE_COMMENT
            elif item is StreamEnd.CLOSED:
                run = await _load_run(request, run_id)
                yield sse_event("end", run.status.value if run is not None else "")
                return
            elif item is StreamEnd.OVERFLOW:
                return
            else:
                data = await asyncio.to_thread(log_lines_json, item, localization)
                yield sse_event("log", data)
