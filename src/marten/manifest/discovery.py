"""Discovery of scripts: every folder in ``SCRIPTS_DIR`` with a ``script.yaml`` is a script.

Everything here does blocking file I/O; call it through ``asyncio.to_thread``.
Invalid manifests never raise: the script is returned with its errors.
"""

import logging
import re
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

import yaml

from marten.manifest.model import (
    LOCAL_TARGET,
    InvalidManifestError,
    ManifestError,
    ScriptManifest,
    load_manifest,
    resolve_local_command,
)

MANIFEST_FILE = "script.yaml"
MAX_MANIFEST_BYTES = 256 * 1024
_SCRIPT_ID_RE = re.compile(r"[a-z0-9_-]+")

Signature = tuple[tuple[str, int | None, int | None], ...]
"""Path, modification time (ns) and size of every watched file; ``None`` when missing."""

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ScriptEntry:
    """A discovered script folder; ``manifest`` is ``None`` when there are ``errors``."""

    id: str
    path: Path
    manifest: ScriptManifest | None
    errors: tuple[ManifestError, ...] = ()
    watched_files: tuple[Path, ...] = ()
    """Files whose change can change the validation result."""

    @property
    def valid(self) -> bool:
        """Whether the script can be run."""
        return self.manifest is not None


class _FileProblemError(Exception):
    """``script.yaml`` cannot be read or parsed into a mapping."""


def _is_script_folder(path: Path) -> bool:
    """Whether ``path`` holds a ``script.yaml``.

    Entries that cannot be inspected count too, so they are listed with an error instead of
    silently disappearing.
    """
    try:
        return path.is_dir() and (path / MANIFEST_FILE).is_file()
    except OSError:
        return True


def _script_folders(scripts_dir: Path) -> list[Path]:
    return sorted(child for child in scripts_dir.iterdir() if _is_script_folder(child))


def _read_manifest_file(path: Path) -> Mapping[object, object]:
    try:
        with path.open("rb") as file:
            raw = file.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        msg = f"cannot read {MANIFEST_FILE}: {exc.strerror}"
        raise _FileProblemError(msg) from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        msg = f"{MANIFEST_FILE} is larger than {MAX_MANIFEST_BYTES // 1024} KiB"
        raise _FileProblemError(msg)
    try:
        data = yaml.safe_load(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        msg = f"{MANIFEST_FILE} is not valid UTF-8"
        raise _FileProblemError(msg) from exc
    except yaml.MarkedYAMLError as exc:
        mark = exc.problem_mark
        where = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        msg = f"invalid YAML{where}: {exc.problem}"
        raise _FileProblemError(msg) from exc
    except yaml.YAMLError as exc:
        msg = f"invalid YAML: {exc}"
        raise _FileProblemError(msg) from exc
    except RecursionError as exc:
        msg = "invalid YAML: nesting too deep"
        raise _FileProblemError(msg) from exc
    if not isinstance(data, dict):
        msg = f"{MANIFEST_FILE} must be a mapping of fields such as name and run"
        raise _FileProblemError(msg)
    return data


def _local_command_file(folder: Path, data: Mapping[object, object]) -> Path | None:
    """The file a local command points to, if it can be told from the raw data."""
    run = data.get("run")
    if not isinstance(run, dict) or run.get("target") != LOCAL_TARGET:
        return None
    command = run.get("command")
    if not isinstance(command, str):
        return None
    try:
        return resolve_local_command(folder, command)
    except ValueError:
        return None


def load_script(folder: Path, host_names: Collection[str], scripts_root: Path) -> ScriptEntry:
    """Load and validate the script in ``folder``; problems are returned as errors."""
    script_id = folder.name
    errors: list[ManifestError] = []
    if not _SCRIPT_ID_RE.fullmatch(script_id):
        errors.append(
            ManifestError(
                "",
                f"folder name {script_id!r} is not a valid script id; "
                "use lowercase letters, digits, - and _",
            )
        )
    try:
        return _load_folder(folder, host_names, scripts_root, errors)
    except OSError as exc:
        problem = f"cannot read the script folder: {exc.strerror}"
    except RuntimeError:  # Path.resolve() on a symlink loop (Python 3.12)
        problem = "cannot resolve the script folder (check for symlink loops)"
    errors.append(ManifestError("", problem))
    return ScriptEntry(script_id, folder, None, tuple(errors), (folder / MANIFEST_FILE,))


def _load_folder(
    folder: Path, host_names: Collection[str], scripts_root: Path, errors: list[ManifestError]
) -> ScriptEntry:
    """The part of :func:`load_script` that touches the file system; may raise ``OSError``."""
    script_id = folder.name
    manifest_path = folder / MANIFEST_FILE
    if not folder.resolve().is_relative_to(scripts_root):
        errors.append(ManifestError("", "script folder resolves outside the scripts folder"))
        return ScriptEntry(script_id, folder, None, tuple(errors), (manifest_path,))
    if not manifest_path.resolve().is_relative_to(scripts_root):
        errors.append(ManifestError("", f"{MANIFEST_FILE} resolves outside the scripts folder"))
        return ScriptEntry(script_id, folder, None, tuple(errors), (manifest_path,))
    try:
        data = _read_manifest_file(manifest_path)
    except _FileProblemError as exc:
        errors.append(ManifestError("", str(exc)))
        return ScriptEntry(script_id, folder, None, tuple(errors), (manifest_path,))
    command_file = _local_command_file(folder, data)
    watched = (manifest_path,) if command_file is None else (manifest_path, command_file)
    manifest: ScriptManifest | None = None
    try:
        manifest = load_manifest(data, script_dir=folder, host_names=host_names)
    except InvalidManifestError as exc:
        errors.extend(exc.errors)
    return ScriptEntry(script_id, folder, None if errors else manifest, tuple(errors), watched)


def discover_scripts(scripts_dir: Path, host_names: Collection[str]) -> list[ScriptEntry]:
    """Find and validate every script in ``scripts_dir``, sorted by id.

    A missing folder yields no scripts. ``OSError`` is raised only when the folder itself
    cannot be listed.
    """
    if not scripts_dir.is_dir():
        logger.warning("Scripts folder %s does not exist; no scripts loaded", scripts_dir)
        return []
    root = scripts_dir.resolve()
    return [load_script(folder, host_names, root) for folder in _script_folders(scripts_dir)]


def _stat(path: Path) -> tuple[str, int | None, int | None]:
    try:
        stat = path.stat()
    except OSError:
        return (str(path), None, None)
    return (str(path), stat.st_mtime_ns, stat.st_size)


def scan_signature(scripts_dir: Path, extra_files: Iterable[Path] = ()) -> Signature:
    """A cheap fingerprint of every ``script.yaml`` in ``scripts_dir`` and of ``extra_files``.

    It changes when a script folder or manifest appears, disappears or is modified.
    """
    manifests: set[Path] = set()
    if scripts_dir.is_dir():
        manifests = {child / MANIFEST_FILE for child in scripts_dir.iterdir() if child.is_dir()}
    return tuple(_stat(path) for path in sorted(manifests | set(extra_files), key=str))


def extend_signature(signature: Signature, files: Iterable[Path]) -> Signature:
    """Add the current state of those ``files`` that ``signature`` does not cover yet."""
    known = {path for path, _, _ in signature}
    added = [_stat(path) for path in set(files) if str(path) not in known]
    return tuple(sorted((*signature, *added), key=lambda item: item[0]))
