"""Output files of a local run: ``<DATA_DIR>/runs/<script>/<run>/output/`` (spec §4, §8).

Scripts write files to ``RUN_OUTPUT_DIR``; the run page lists them, previews text files and
offers every file for download. Paths come from URLs, so every file is checked to be a
regular file inside the run's output folder, reached without symbolic links: a script that
links to ``/config/secrets.env`` must not get it shown. Every function here is blocking:
call it in a worker thread.
"""

import os
import stat
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from marten.logs.paths import RUNS_FOLDER, run_folder

OUTPUT_FOLDER = "output"
"""The folder inside a run's folder that a local run gets as ``RUN_OUTPUT_DIR``."""

MAX_LISTED_FILES = 200
"""The run page lists at most this many output files."""

MAX_VISITED_ENTRIES = 10_000
"""Listing stops after this many folder entries (files, folders, links and others), so a
huge tree cannot slow down every load of the run page; the listing is then truncated."""

MAX_DEPTH = 32
"""Folders nested deeper below the output folder are not listed (the listing is truncated)."""

MAX_PREVIEW_BYTES = 1024 * 1024
"""Larger files can be downloaded but not previewed."""

PREVIEW_SUFFIXES = frozenset(
    {
        ".md",
        ".markdown",
        ".txt",
        ".text",
        ".log",
        ".json",
        ".jsonl",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".xml",
        ".html",
    }
)
"""Files with these suffixes (any case) are previewed as text."""

_FOLDER_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


@dataclass(frozen=True)
class OutputFile:
    """One output file: ``path`` relative to the output folder, with ``/`` separators."""

    path: str
    size: int
    modified: datetime
    previewable: bool


@dataclass(frozen=True)
class OutputListing:
    """The files of an output folder, sorted by path; ``truncated`` when more exist."""

    files: list[OutputFile]
    truncated: bool


class NoPreviewReason(Enum):
    """Why a file has no preview."""

    NOT_TEXT = "not_text"
    """Its suffix is not one of :data:`PREVIEW_SUFFIXES`, or it is not valid UTF-8."""
    TOO_LARGE = "too_large"
    """It is larger than :data:`MAX_PREVIEW_BYTES`."""


class NoPreviewError(Exception):
    """The file gets no preview, for :attr:`reason`."""

    def __init__(self, reason: NoPreviewReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


def output_folder(data_dir: Path, script_id: str, run_id: int) -> Path:
    """The output folder of one run: ``<DATA_DIR>/runs/<script>/<run>/output``."""
    return run_folder(data_dir, script_id, run_id) / OUTPUT_FOLDER


def _is_name(value: str) -> bool:
    """Whether ``value`` is one usable path component that can be shown and put in a URL.

    Refused: empty, ``.``, ``..``, names with ``/``, ``\\`` or NUL and names that are not
    valid UTF-8 (on Linux, undecodable bytes arrive as surrogate escapes).
    """
    if value in {"", ".", ".."} or any(char in value for char in "/\\\x00"):
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _open_output_root(data_dir: Path, script_id: str, run_id: int) -> int | None:
    """A descriptor of the run's output folder, or ``None`` when it is missing or refused.

    The folder is opened one component at a time below ``<DATA_DIR>/runs`` with
    ``O_NOFOLLOW``, so a symbolic link anywhere on the way is refused even when it appears
    after a check. The caller closes the descriptor.
    """
    if not _is_name(script_id):
        return None
    try:
        descriptor = os.open(data_dir / RUNS_FOLDER, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        for name in (script_id, str(run_id), OUTPUT_FOLDER):
            child = os.open(name, _FOLDER_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
    except OSError:
        os.close(descriptor)
        return None
    return descriptor


def is_previewable(path: str, size: int) -> bool:
    """Whether a file of this name and size gets a preview (it must also be valid UTF-8)."""
    return PurePosixPath(path).suffix.lower() in PREVIEW_SUFFIXES and size <= MAX_PREVIEW_BYTES


class _Walk:
    """What :func:`list_output_files` has found so far."""

    def __init__(self) -> None:
        self.files: list[OutputFile] = []
        self.visited = 0
        self.truncated = False


def _walk(folder: int, prefix: str, depth: int, walk: _Walk) -> None:
    """Add the regular files below the open ``folder`` to ``walk``; ``prefix`` names it.

    Subfolders are opened with ``O_NOFOLLOW`` relative to their parent. Stops, marking the
    walk truncated, after :data:`MAX_VISITED_ENTRIES` entries or below :data:`MAX_DEPTH`.
    """
    subfolders: list[str] = []
    with os.scandir(folder) as entries:
        for entry in entries:
            walk.visited += 1
            if walk.visited > MAX_VISITED_ENTRIES:
                walk.truncated = True
                return
            if not _is_name(entry.name):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    subfolders.append(entry.name)
                elif entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    path = f"{prefix}{entry.name}"
                    modified = datetime.fromtimestamp(info.st_mtime, UTC)
                    previewable = is_previewable(path, info.st_size)
                    walk.files.append(OutputFile(path, info.st_size, modified, previewable))
            except OSError:
                continue
    for name in sorted(subfolders):
        if depth >= MAX_DEPTH:
            walk.truncated = True
            return
        try:
            child = os.open(name, _FOLDER_FLAGS, dir_fd=folder)
        except OSError:
            continue
        try:
            _walk(child, f"{prefix}{name}/", depth + 1, walk)
        finally:
            os.close(child)
        if walk.truncated:
            return


def list_output_files(data_dir: Path, script_id: str, run_id: int) -> OutputListing:
    """The regular files in the run's output folder and its subfolders, sorted by path.

    Symbolic links (to files or folders), other special files and names that are not valid
    UTF-8 are left out. At most :data:`MAX_LISTED_FILES` files are returned, the first ones
    by path; ``truncated`` also when the folder tree is too large to read in full. A missing
    or refused folder has no files.
    """
    root = _open_output_root(data_dir, script_id, run_id)
    if root is None:
        return OutputListing([], truncated=False)
    walk = _Walk()
    try:
        _walk(root, "", 0, walk)
    finally:
        os.close(root)
    files = sorted(walk.files, key=lambda file: file.path)
    truncated = walk.truncated or len(files) > MAX_LISTED_FILES
    return OutputListing(files[:MAX_LISTED_FILES], truncated)


def open_output_file(data_dir: Path, script_id: str, run_id: int, path: str) -> BinaryIO | None:
    """Open an output file of the run for reading, or return ``None``.

    ``path`` is relative to the output folder with ``/`` separators, as listed by
    :func:`list_output_files`. Refused: absolute paths, ``.``/``..`` or empty components,
    backslashes, any symbolic link on the way and anything that is not a regular file.
    """
    parts = path.split("/")
    if not all(_is_name(part) for part in parts):
        return None
    descriptor = _open_output_root(data_dir, script_id, run_id)
    if descriptor is None:
        return None
    try:
        for part in parts[:-1]:
            child = os.open(part, _FOLDER_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        file_descriptor = os.open(parts[-1], _FILE_FLAGS, dir_fd=descriptor)
    except OSError:
        return None
    finally:
        os.close(descriptor)
    if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
        os.close(file_descriptor)
        return None
    return os.fdopen(file_descriptor, "rb")


def read_preview(file: BinaryIO, path: str) -> str:
    """The text of an opened output file for its preview.

    Raises :class:`NoPreviewError` when the file gets no preview: its suffix is not a text
    one, it is too large or it is not valid UTF-8.
    """
    if PurePosixPath(path).suffix.lower() not in PREVIEW_SUFFIXES:
        raise NoPreviewError(NoPreviewReason.NOT_TEXT)
    data = file.read(MAX_PREVIEW_BYTES + 1)
    if len(data) > MAX_PREVIEW_BYTES:
        raise NoPreviewError(NoPreviewReason.TOO_LARGE)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise NoPreviewError(NoPreviewReason.NOT_TEXT) from None
