"""The favicon at the app root, for browsers and tools that ask for ``/favicon.ico`` directly.

Pages link their icons under ``static/icons/``; like other static assets the icon is public.
"""

from fastapi import APIRouter
from starlette.responses import FileResponse

from marten.web.rendering import STATIC_DIR
from marten.web.security import public

FAVICON = STATIC_DIR / "icons" / "favicon.ico"

router = APIRouter()


@router.get("/favicon.ico", name="favicon", include_in_schema=False)
@public
async def favicon() -> FileResponse:
    """The app icon, the same file as ``static/icons/favicon.ico``."""
    return FileResponse(FAVICON, media_type="image/vnd.microsoft.icon")
