"""Run Alembic migrations from the app (at startup) instead of the ``alembic`` command."""

from pathlib import Path
from typing import Literal

from alembic import command
from alembic.autogenerate.api import AutogenContext
from alembic.config import Config

from marten.db.engine import database_url
from marten.db.types import UTCDateTime

SCRIPT_LOCATION = str(Path(__file__).parent / "migrations")
"""The migration scripts ship inside the package, so the installed app can run them."""

DATABASE_URL_ATTRIBUTE = "database_url"
"""Key in ``Config.attributes`` that tells ``env.py`` which database to migrate."""


def alembic_config(url: str) -> Config:
    """Build an Alembic configuration for ``url`` without an ``alembic.ini`` file."""
    config = Config()
    # Options go through configparser interpolation, where % must be doubled.
    config.set_main_option("script_location", SCRIPT_LOCATION.replace("%", "%%"))
    config.attributes[DATABASE_URL_ATTRIBUTE] = url
    return config


def upgrade_database(data_dir: Path) -> None:
    """Create ``data_dir`` if needed and upgrade its database to the latest revision.

    Blocking: call it through ``asyncio.to_thread`` from async code.
    """
    data_dir.mkdir(parents=True, exist_ok=True)
    command.upgrade(alembic_config(database_url(data_dir)), "head")


def render_item(kind: str, obj: object, autogen_context: AutogenContext) -> str | Literal[False]:
    """Autogenerate hook: render app column types as plain SQLAlchemy types.

    Migrations must stay valid when the app code changes, so they never import it.
    """
    if kind == "type" and isinstance(obj, UTCDateTime):
        return "sa.DateTime()"
    return False
