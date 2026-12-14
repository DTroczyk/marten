"""Run detail page and its live log stream (spec §8).

While a run is active the page loads ``static/js/run-log.js``, which follows the log through
Server-Sent Events and reloads the page when the run ends; finished runs show the whole log.
"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.responses import Response, StreamingResponse

from marten.config import Settings
from marten.db.models import Run
from marten.logs.live import KEEPALIVE, LogItem, follow_log
from marten.logs.paths import log_path
from marten.logs.writer import load_log
from marten.runner.output import StreamEnd
from marten.runner.service import RunService
from marten.web.rendering import render
from marten.web.sse import KEEPALIVE_COMMENT, sse_event

router = APIRouter()

SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
"""No caching, and no response buffering by nginx-style reverse proxies."""


async def _load_run(request: Request, run_id: int) -> Run | None:
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.db_sessionmaker
    async with sessionmaker() as session:
        return await session.get(Run, run_id)


@router.get("/runs/{run_id:int}", name="run_detail")
async def run_detail(request: Request, run_id: int) -> Response:
    """Status, trigger, timings and exit code of a run, with its log (live while active)."""
    run = await _load_run(request, run_id)
    if run is None:
        return render(request, "not_found.html", status_code=404)
    runs: RunService = request.app.state.runs
    live = runs.live_log(run_id) is not None
    log_text: str | None = ""
    if not live:
        settings: Settings = request.app.state.settings
        path = log_path(settings.data_dir, run.script_id, run.id)
        log_text = await asyncio.to_thread(load_log, path)
    return render(request, "run.html", {"run": run, "live": live, "log_text": log_text})


@router.get("/runs/{run_id:int}/log/stream", name="run_log_stream")
async def run_log_stream(request: Request, run_id: int) -> Response:
    """The run's log as Server-Sent Events: ``log`` events, then ``end`` with the status.

    ``log`` carries lines of the log file; ``end`` is sent when the run has ended. When the
    reader falls behind the stream closes without ``end``, and the browser reconnects and
    receives the whole log again.
    """
    run = await _load_run(request, run_id)
    if run is None:
        raise HTTPException(status_code=404)
    settings: Settings = request.app.state.settings
    runs: RunService = request.app.state.runs
    items = follow_log(log_path(settings.data_dir, run.script_id, run.id), runs.live_log(run_id))
    return StreamingResponse(
        _log_events(request, run_id, items), media_type="text/event-stream", headers=SSE_HEADERS
    )


async def _log_events(
    request: Request, run_id: int, items: AsyncGenerator[LogItem]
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
                yield sse_event("log", "\n".join(item))
