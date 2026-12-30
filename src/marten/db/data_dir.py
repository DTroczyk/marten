"""Startup check that the app can write to ``DATA_DIR`` before the database is opened."""

import os
from pathlib import Path

from marten.config import ConfigurationError
from marten.db.engine import DATABASE_FILENAME

DATABASE_FILES = (DATABASE_FILENAME, f"{DATABASE_FILENAME}-wal", f"{DATABASE_FILENAME}-shm")
"""The SQLite database and the files it keeps next to it in WAL mode."""


def _access_hint() -> str:
    uid, gid = os.geteuid(), os.getegid()
    return (
        f"the app runs as uid {uid} (gid {gid}); give that user write access "
        f"(e.g. chown -R {uid}:{gid} on the folder); in the container the entrypoint does "
        "this from PUID/PGID, but not when the container is started with an explicit `user:`"
    )


def _not_writable(path: Path) -> str:
    return f"DATA_DIR: {path} is not writable (owner uid {path.stat().st_uid}); {_access_hint()}"


def check_data_dir_writable(data_dir: Path) -> None:
    """Create ``data_dir`` if needed and check that this process can write to it.

    The database files already in it must be writable too, so that a partly re-owned
    folder is reported here rather than as a database traceback later. ``os.access`` is
    used instead of writing a probe file: it is cheap, leaves nothing behind and reports
    both a wrong owner or mode and a read-only mount. Raises
    :class:`~marten.config.ConfigurationError` naming the path and the uid the app runs as.
    """
    if data_dir.exists() and not data_dir.is_dir():
        raise ConfigurationError(
            [f"DATA_DIR: {data_dir} is not a directory; point DATA_DIR at a directory"]
        )
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        reason = exc.strerror or type(exc).__name__
        raise ConfigurationError(
            [f"DATA_DIR: cannot create {data_dir} ({reason}); {_access_hint()}"]
        ) from None
    if not os.access(data_dir, os.W_OK | os.X_OK):
        raise ConfigurationError([_not_writable(data_dir)])
    for name in DATABASE_FILES:
        path = data_dir / name
        if path.exists() and not os.access(path, os.W_OK):
            raise ConfigurationError([_not_writable(path)])
