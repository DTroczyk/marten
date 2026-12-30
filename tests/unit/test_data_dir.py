"""Tests for the startup check of ``DATA_DIR``."""

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from marten.config import ConfigurationError
from marten.db.data_dir import check_data_dir_writable
from marten.db.engine import DATABASE_FILENAME
from tests.conftest import needs_non_root


@contextmanager
def read_only(path: Path) -> Iterator[None]:
    """Remove write permission from ``path`` for the duration of the block."""
    mode = path.stat().st_mode
    path.chmod(0o500 if path.is_dir() else 0o400)
    try:
        yield
    finally:
        path.chmod(mode)


def problem_for(data_dir: Path) -> str:
    with pytest.raises(ConfigurationError) as info:
        check_data_dir_writable(data_dir)
    [problem] = info.value.problems
    return problem


def test_writable_data_dir_passes_and_is_created(tmp_path: Path) -> None:
    data_dir = tmp_path / "missing" / "data"
    check_data_dir_writable(data_dir)
    assert data_dir.is_dir()
    (data_dir / DATABASE_FILENAME).write_text("")
    check_data_dir_writable(data_dir)


@needs_non_root
def test_data_dir_without_write_permission_is_rejected(tmp_path: Path) -> None:
    with read_only(tmp_path):
        problem = problem_for(tmp_path)
    assert problem.startswith(
        f"DATA_DIR: {tmp_path} is not writable (owner uid {tmp_path.stat().st_uid}); "
    )
    assert f"the app runs as uid {os.geteuid()} (gid {os.getegid()})" in problem
    assert "PUID/PGID" in problem
    assert "`user:`" in problem


@needs_non_root
@pytest.mark.parametrize("name", [DATABASE_FILENAME, f"{DATABASE_FILENAME}-wal"])
def test_database_file_without_write_permission_is_rejected(tmp_path: Path, name: str) -> None:
    database = tmp_path / name
    database.write_text("")
    with read_only(database):
        problem = problem_for(tmp_path)
    assert problem.startswith(
        f"DATA_DIR: {database} is not writable (owner uid {database.stat().st_uid}); "
    )
    assert f"the app runs as uid {os.geteuid()}" in problem


@needs_non_root
def test_data_dir_that_cannot_be_created_is_rejected(tmp_path: Path) -> None:
    with read_only(tmp_path):
        problem = problem_for(tmp_path / "data")
    assert problem.startswith(f"DATA_DIR: cannot create {tmp_path / 'data'} (Permission denied); ")
    assert f"the app runs as uid {os.geteuid()}" in problem


def test_data_dir_that_is_a_file_is_rejected(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    data_dir.write_text("")
    problem = problem_for(data_dir)
    assert problem == f"DATA_DIR: {data_dir} is not a directory; point DATA_DIR at a directory"
