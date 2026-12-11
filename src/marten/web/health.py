"""Unauthenticated health endpoint used by Docker and reverse proxies."""

from fastapi import APIRouter
from pydantic import BaseModel

from marten import __version__
from marten.web.security import public

router = APIRouter()


class Health(BaseModel):
    """Response of ``GET /health``."""

    status: str
    version: str


@router.get("/health", name="health")
@public
async def health() -> Health:
    """Report that the app is up, with its version."""
    return Health(status="ok", version=__version__)
