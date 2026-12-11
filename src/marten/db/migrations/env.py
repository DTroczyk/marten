"""Alembic environment: migrates the app database with the app's async engine.

Called from the app (``marten.db.migrate``), the database URL comes from the Alembic config;
called from the ``alembic`` command, it comes from the app settings (``DATA_DIR``).
"""

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy.engine import Connection

from marten.config import load_settings
from marten.db.engine import create_engine, database_url
from marten.db.migrate import DATABASE_URL_ATTRIBUTE, render_item
from marten.db.models import Base

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)


def _url() -> str:
    url = config.attributes.get(DATABASE_URL_ATTRIBUTE)
    if isinstance(url, str):
        return url
    data_dir = load_settings().data_dir
    data_dir.mkdir(parents=True, exist_ok=True)
    return database_url(data_dir)


def _disable_sqlite_foreign_keys(connection: Connection) -> None:
    """Turn foreign keys off for this connection while migrating.

    Batch mode rebuilds a table and drops the old one; with foreign keys on, SQLite deletes
    its rows first, firing ON DELETE actions in other tables (e.g. clearing
    ``scheduled_runs.run_id``). The pragma only works outside a transaction.
    """
    if connection.dialect.name == "sqlite":
        connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
        connection.commit()


def _run_migrations(connection: Connection) -> None:
    _disable_sqlite_foreign_keys(connection)
    # Batch mode lets later migrations alter tables on SQLite (copy and move).
    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        render_as_batch=True,
        render_item=render_item,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async_migrations() -> None:
    engine = create_engine(_url())
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_migrations)
    finally:
        await engine.dispose()


if context.is_offline_mode():
    msg = "offline (--sql) migrations are not supported"
    raise RuntimeError(msg)

asyncio.run(_run_async_migrations())
