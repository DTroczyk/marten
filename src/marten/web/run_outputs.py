"""Output files of a run: preview and download (spec §8).

The run page lists the files a local run wrote to ``RUN_OUTPUT_DIR``
(:func:`~marten.logs.outputs.list_output_files`). Text files get a preview page with a
"Copy" button (``static/js/copy.js``); the preview masks the script's current secrets and the
app's secret settings, like the run's parameters, and is hidden when they cannot be read.
Every file can be downloaded as it is. Files are named by a ``path`` query parameter,
relative to the output folder.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import PurePosixPath
from typing import BinaryIO
from urllib.parse import quote

from fastapi import APIRouter, Request
from starlette.responses import Response, StreamingResponse

from marten.config import Settings
from marten.db.models import Run
from marten.logs.outputs import NoPreviewError, open_output_file, read_preview
from marten.manifest import ManifestRegistry
from marten.manifest.model import LOCAL_TARGET
from marten.runner.service import RunService
from marten.web.rendering import render
from marten.web.runs import find_run

DOWNLOAD_CHUNK_BYTES = 64 * 1024
"""Bytes read per step while a download is sent."""

router = APIRouter()


async def _open(request: Request, run_id: str) -> tuple[Run, str, BinaryIO] | None:
    """The run, the requested path and the opened file; ``None`` when any of them is missing.

    Only local runs have output files.
    """
    run = await find_run(request, run_id)
    if run is None or run.target != LOCAL_TARGET:
        return None
    path = request.query_params.get("path", "")
    settings: Settings = request.app.state.settings
    file = await asyncio.to_thread(open_output_file, settings.data_dir, run.script_id, run.id, path)
    return (run, path, file) if file is not None else None


def content_disposition(path: str) -> str:
    """An ``attachment`` header value that names the file, also when its name is not ASCII.

    ``filename`` is an ASCII fallback (other characters, quotes and backslashes become
    ``_``); ``filename*`` carries the exact name (RFC 6266).
    """
    name = PurePosixPath(path).name
    fallback = "".join(
        char if " " <= char <= "~" and char not in {'"', "\\"} else "_" for char in name
    )
    return f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(name, safe='')}"


async def _chunks(file: BinaryIO) -> AsyncIterator[bytes]:
    """The content of ``file`` in pieces read in a worker thread; closes the file at the end.

    The file is closed without awaiting: a cancelled download (the client went away) would
    cancel an awaited close too. Closing a file opened for reading does not block.
    """
    try:
        while chunk := await asyncio.to_thread(file.read, DOWNLOAD_CHUNK_BYTES):
            yield chunk
    finally:
        file.close()


@router.get("/runs/{run_id}/output", name="run_output_download")
async def download(request: Request, run_id: str) -> Response:
    """Download an output file of the run as it is."""
    opened = await _open(request, run_id)
    if opened is None:
        return render(request, "not_found.html", status_code=404)
    _, path, file = opened
    headers = {
        "Content-Disposition": content_disposition(path),
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    return StreamingResponse(_chunks(file), media_type="application/octet-stream", headers=headers)


@router.get("/runs/{run_id}/output/preview", name="run_output_preview")
async def preview(request: Request, run_id: str) -> Response:
    """The text of an output file with secrets masked, a "Copy" button and a download link.

    Files that are not text, too large or not valid UTF-8 get a page that explains it and
    offers the download. The text is hidden when the script's secrets cannot be read.
    """
    opened = await _open(request, run_id)
    if opened is None:
        return render(request, "not_found.html", status_code=404)
    run, path, file = opened
    text: str | None = None
    no_preview = None
    try:
        text = await asyncio.to_thread(read_preview, file, path)
    except NoPreviewError as exc:
        no_preview = exc.reason.value
    finally:
        file.close()
    hidden = False
    if text is not None:
        runs: RunService = request.app.state.runs
        masker = await runs.display_masker(run.script_id)
        hidden = masker is None
        # Masking up to 1 MiB of text takes a while: keep it off the event loop.
        text = await asyncio.to_thread(masker.mask, text) if masker is not None else None
    registry: ManifestRegistry = request.app.state.manifests
    entry = registry.get(run.script_id)
    context = {
        "run": run,
        "path": path,
        "text": text,
        "no_preview": no_preview,
        "hidden": hidden,
        "script_name": entry.manifest.name if entry and entry.manifest else run.script_id,
        "section": "runs",
    }
    return render(request, "run_output.html", context)
