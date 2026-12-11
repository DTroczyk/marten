"""FastAPI application factory."""

from fastapi import FastAPI

from marten import __version__
from marten.config import Settings, load_settings
from marten.web import health


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app; routes are served under ``BASE_PATH``.

    Without ``settings`` they are loaded from the environment, which is how
    ``uvicorn --factory`` and the reloader call it.
    """
    settings = settings if settings is not None else load_settings()
    # Interactive API docs would be unauthenticated routes, so they are disabled.
    app = FastAPI(
        title="Marten", version=__version__, docs_url=None, redoc_url=None, openapi_url=None
    )
    app.state.settings = settings
    app.include_router(health.router, prefix=settings.base_path)
    return app
