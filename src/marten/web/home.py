"""Home page; a placeholder until the script list arrives (M1-04)."""

from fastapi import APIRouter, Request
from starlette.responses import Response

from marten.web.rendering import render

router = APIRouter()


@router.get("/", name="home")
async def home(request: Request) -> Response:
    """Show that the user is signed in, with a way to sign out."""
    return render(request, "home.html")
