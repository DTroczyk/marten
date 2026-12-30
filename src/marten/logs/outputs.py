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


def _checked_root(data_dir: Path, script_id: str, run_id: int) -> Path | None:
    """The run's output folder if it is a real folder at its expected place, else ``None``.

    A folder reached through a symbolic link (any part of the path below ``DATA_DIR/runs``)
    or a script id that is not a single path component is refused.
    """
    runs_root = (data_dir / RUNS_FOLDER).resolve()
    expected = runs_root / script_id / str(run_id) / OUTPUT_FOLDER
    if expected.parent.parent.parent != runs_root:
        return None
    folder = output_folder(data_dir, script_id, run_id)
    try:
        if folder.resolve(strict=True) != expected or not folder.is_dir():
            return None
    except (OSError, RuntimeError):
        return None
    return expected


def is_previewable(path: str, size: int) -> bool:
    """Whether a file of this name and size gets a preview (it must also be valid UTF-8)."""
    return PurePosixPath(path).suffix.lower() in PREVIEW_SUFFIXES and size <= MAX_PREVIEW_BYTES


def list_output_files(data_dir: Path, script_id: str, run_id: int) -> OutputListing:
    """The regular files in the run's output folder and its subfolders, sorted by path.

    Symbolic links (to files or folders) and other special files are left out. At most
    :data:`MAX_LISTED_FILES` files are returned. A missing or refused folder has no files.
    """
    root = _checked_root(data_dir, script_id, run_id)
    if root is None:
        return OutputListing([], truncated=False)
    found: list[OutputFile] = []
    truncated = False
    for folder, dirnames, filenames in os.walk(root, onerror=None, followlinks=False):
        dirnames.sort()
        for name in sorted(filenames):
            try:
                info = os.lstat(os.path.join(folder, name))
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            if len(found) == MAX_LISTED_FILES:
                truncated = True
                break
            relative = Path(folder, name).relative_to(root).as_posix()
            modified = datetime.fromtimestamp(info.st_mtime, UTC)
            previewable = is_previewable(relative, info.st_size)
            found.append(OutputFile(relative, info.st_size, modified, previewable))
        if truncated:
            break
    found.sort(key=lambda file: file.path)
    return OutputListing(found, truncated)


def _relative_parts(path: str) -> tuple[str, ...] | None:
    """The components of a relative path from a URL, or ``None`` when it is not one."""
    if not path or "\\" in path or "\x00" in path or path.startswith("/"):
        return None
    parts = tuple(path.split("/"))
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return parts


def open_output_file(data_dir: Path, script_id: str, run_id: int, path: str) -> BinaryIO | None:
    """Open an output file of the run for reading, or return ``None``.

    ``path`` is relative to the output folder with ``/`` separators, as listed by
    :func:`list_output_files`. Refused: absolute paths, ``.``/``..`` or empty components,
    backslashes, any symbolic link on the way and anything that is not a regular file.
    """
    root = _checked_root(data_dir, script_id, run_id)
    parts = _relative_parts(path)
    if root is None or parts is None:
        return None
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    folder_flags = flags | os.O_DIRECTORY
    descriptors: list[int] = []
    try:
        descriptors.append(os.open(root, folder_flags))
        for part in parts[:-1]:
            descriptors.append(os.open(part, folder_flags, dir_fd=descriptors[-1]))
        file_descriptor = os.open(parts[-1], flags, dir_fd=descriptors[-1])
    except OSError:
        return None
    finally:
        for descriptor in descriptors:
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
