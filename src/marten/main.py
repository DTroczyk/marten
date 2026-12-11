"""FastAPI application factory."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from marten import __version__
from marten.config import Settings, load_settings
from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.manifest import ManifestRegistry
from marten.web import health


def manifest_registry(app: FastAPI) -> ManifestRegistry:
    """The registry of discovered scripts stored on ``app.state``."""
    registry: ManifestRegistry = app.state.manifests
    return registry


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the database and start background services; stop them at shutdown."""
    settings: Settings = app.state.settings
    # Alembic is blocking and runs its own event loop, so it gets a worker thread.
    await asyncio.to_thread(upgrade_database, settings.data_dir)
    engine = create_engine(database_url(settings.data_dir))
    app.state.db_engine = engine
    app.state.db_sessionmaker = create_sessionmaker(engine)
    try:
        async with manifest_registry(app):
            yield
    finally:
        await engine.dispose()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app; routes are served under ``BASE_PATH``.

    Without ``settings`` they are loaded from the environment, which is how
    ``uvicorn --factory`` and the reloader call it.
    """
    settings = settings if settings is not None else load_settings()
    # Interactive API docs would be unauthenticated routes, so they are disabled.
    app = FastAPI(
        title="Marten",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.manifests = ManifestRegistry(settings.scripts_dir, settings.host_names)
    app.include_router(health.router, prefix=settings.base_path)
    return app
