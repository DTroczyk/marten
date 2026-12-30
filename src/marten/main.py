"""FastAPI application factory."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI
from fastapi.staticfiles import StaticFiles

from marten import __version__
from marten.auth.authenticator import create_authenticator
from marten.auth.ratelimit import LoginGate
from marten.auth.sessions import SessionManager
from marten.config import (
    Settings,
    inherited_script_environment,
    load_settings,
    secret_setting_values,
)
from marten.db.engine import create_engine, create_sessionmaker, database_url
from marten.db.migrate import upgrade_database
from marten.events.lifecycle import running_events
from marten.hardening import make_process_undumpable
from marten.logging_setup import masked_app_log
from marten.manifest import ManifestRegistry
from marten.masking import SecretsInUse
from marten.runner.hosts import hosts_from_settings
from marten.runner.secrets import SECRETS_FILE, SecretsEnvProvider
from marten.runner.service import RunService
from marten.scheduler.service import Scheduler
from marten.web import health, icons, language, login, run_outputs, scripts
from marten.web import runs as run_pages
from marten.web.errors import UnhandledErrorMiddleware
from marten.web.headers import SecurityHeadersMiddleware
from marten.web.i18n import I18n
from marten.web.rendering import STATIC_DIR, create_templates
from marten.web.security import (
    AuthenticationRequired,
    InvalidCsrfToken,
    handle_authentication_required,
    require_authentication,
    require_csrf_token,
)


def manifest_registry(app: FastAPI) -> ManifestRegistry:
    """The registry of discovered scripts stored on ``app.state``."""
    registry: ManifestRegistry = app.state.manifests
    return registry


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open the database and start background services; stop them at shutdown."""
    # Scripts run as the same user: keep them from reading this process's environment.
    make_process_undumpable()
    settings: Settings = app.state.settings
    # Set by begin_shutdown; live-log streams end when it is set.
    app.state.shutting_down = asyncio.Event()
    # Alembic is blocking and runs its own event loop, so it gets a worker thread.
    await asyncio.to_thread(upgrade_database, settings.data_dir)
    engine = create_engine(database_url(settings.data_dir))
    app.state.db_engine = engine
    app.state.db_sessionmaker = create_sessionmaker(engine)
    # The app log and AppError events are masked with these and the secrets of active runs.
    secrets_in_use = SecretsInUse(secret_setting_values(settings).values())
    with masked_app_log(secrets_in_use):
        try:
            async with (
                running_events(settings, secrets_in_use) as events,
                manifest_registry(app) as registry,
            ):
                app.state.events = events
                runs = RunService(
                    settings=settings,
                    sessionmaker=app.state.db_sessionmaker,
                    registry=registry,
                    events=events,
                    secrets=SecretsEnvProvider(settings.config_dir / SECRETS_FILE),
                    inherited_environment=inherited_script_environment(),
                    secrets_in_use=secrets_in_use,
                )
                await runs.start()
                app.state.runs = runs
                try:
                    scheduler = Scheduler(
                        sessionmaker=app.state.db_sessionmaker,
                        registry=registry,
                        runs=runs,
                        timezone=settings.timezone,
                    )
                    await scheduler.start()
                    app.state.scheduler = scheduler
                    try:
                        yield
                    finally:
                        # No scheduled run may start while the run service shuts down.
                        await scheduler.stop()
                finally:
                    await runs.aclose()
        finally:
            await engine.dispose()


def begin_shutdown(app: FastAPI) -> None:
    """Tell long-lived responses (live-log streams) that the server is shutting down.

    The server calls this when it stops accepting connections: it waits for open
    connections to close before the lifespan shutdown interrupts active runs, and a live-log
    stream would otherwise stay open until its run ends. Does nothing before startup.
    """
    shutting_down: asyncio.Event | None = getattr(app.state, "shutting_down", None)
    if shutting_down is not None:
        shutting_down.set()


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the app; routes are served under ``BASE_PATH``.

    Without ``settings`` they are loaded from the environment, which is how
    ``uvicorn --factory`` and the reloader call it. Every route requires authentication
    unless marked public, and every state-changing request needs a CSRF token.
    Raises :class:`~marten.config.ConfigurationError` for an unsupported ``AUTH_MODE`` or a
    ``DEFAULT_LANGUAGE`` without a catalog, and :class:`~marten.web.i18n.CatalogError` when
    the catalogs have not been compiled.
    """
    settings = settings if settings is not None else load_settings()
    sessions = SessionManager(settings)
    authenticator = create_authenticator(settings, sessions)
    # Interactive API docs would be unauthenticated routes, so they are disabled.
    app = FastAPI(
        title="Marten",
        version=__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
        dependencies=[Depends(require_authentication), Depends(require_csrf_token)],
    )
    app.state.settings = settings
    app.state.manifests = ManifestRegistry(
        settings.scripts_dir, frozenset(hosts_from_settings(settings))
    )
    app.state.sessions = sessions
    app.state.authenticator = authenticator
    # Login attempts are checked one at a time (rate limit consistency, argon2 memory).
    app.state.login_gate = LoginGate()
    app.state.i18n = I18n.from_settings(settings)
    app.state.templates = create_templates()
    app.add_exception_handler(AuthenticationRequired, handle_authentication_required)
    app.add_exception_handler(InvalidCsrfToken, login.handle_invalid_csrf_token)
    app.add_middleware(UnhandledErrorMiddleware)
    # Added last, so it is the outermost: the plain 500 from UnhandledErrorMiddleware gets
    # the headers too.
    app.add_middleware(SecurityHeadersMiddleware)

    prefix = settings.base_path
    app.include_router(health.router, prefix=prefix)
    app.include_router(icons.router, prefix=prefix)
    app.include_router(login.router, prefix=prefix)
    app.include_router(language.router, prefix=prefix)
    app.include_router(scripts.router, prefix=prefix)
    app.include_router(run_pages.router, prefix=prefix)
    app.include_router(run_outputs.router, prefix=prefix)
    app.mount(f"{prefix}/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app
