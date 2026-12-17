"""Discovery of scripts: every folder in ``SCRIPTS_DIR`` with a ``script.yaml`` is a script.

Everything here does blocking file I/O; call it through ``asyncio.to_thread``.
Invalid manifests never raise: the script is returned with its errors.
"""

import logging
import re
import traceback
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
MAX_MANIFEST_NODES = 400_000
"""YAML nodes in ``script.yaml`` with every alias expanded.

Without aliases a file holds at most 1.5 nodes per byte: a node takes no bytes of its own
only as the implicit null key or value of a mapping, and the densest case is a flow
sequence of ``?`` items (``[?,?,?]``), each a single-pair mapping of two nulls, so three
nodes per two bytes. The limit is above 1.5 x :data:`MAX_MANIFEST_BYTES`, so only aliases
reach it: it stops alias bombs, small files that alias a large mapping thousands of times
and would otherwise take minutes and gigabytes to validate.
"""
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


class _ManifestLoader(yaml.SafeLoader):
    """``SafeLoader`` that reports values it cannot convert as YAML errors with a position.

    PyYAML raises a bare ``ValueError`` or ``OverflowError`` for an impossible date such as
    ``2023-02-29`` or an integer with more than 4300 digits.
    """

    def construct_object(self, node: yaml.Node, deep: bool = False) -> object:
        try:
            return super().construct_object(node, deep)
        except (ValueError, OverflowError) as exc:
            msg = "value cannot be converted (an impossible date or a number with too many digits?)"
            raise yaml.constructor.ConstructorError(None, None, msg, node.start_mark) from exc


def _children(node: yaml.Node) -> list[yaml.Node]:
    if isinstance(node, yaml.MappingNode):
        return [child for pair in node.value for child in pair]
    if isinstance(node, yaml.SequenceNode):
        return list(node.value)
    return []


def _check_expanded_size(root: yaml.Node) -> None:
    """Reject documents with more than :data:`MAX_MANIFEST_NODES` nodes or recursive aliases.

    Aliases make the node graph a DAG; the expanded size of every node is computed once,
    iteratively, so neither time nor stack depth depends on how often a node is aliased.
    """
    sizes: dict[int, int] = {}
    open_nodes: set[int] = set()
    stack: list[tuple[yaml.Node, bool]] = [(root, False)]
    while stack:
        node, finished = stack.pop()
        key = id(node)
        if finished:
            open_nodes.discard(key)
            sizes[key] = 1 + sum(sizes[id(child)] for child in _children(node))
            if sizes[key] > MAX_MANIFEST_NODES:
                msg = (
                    f"{MANIFEST_FILE} has more than {MAX_MANIFEST_NODES:,} YAML nodes "
                    "with aliases expanded"
                )
                raise _FileProblemError(msg)
            continue
        if key in sizes:
            continue
        if key in open_nodes:
            msg = "invalid YAML: an alias refers to a node that contains it"
            raise _FileProblemError(msg)
        open_nodes.add(key)
        stack.append((node, True))
        stack.extend((child, False) for child in _children(node))


def _parse_yaml(text: str) -> object:
    """Like ``yaml.safe_load`` but with :class:`_ManifestLoader` and the size check."""
    loader = _ManifestLoader(text)
    try:
        node = loader.get_single_node()
        if node is None:
            return None
        _check_expanded_size(node)
        return loader.construct_document(node)
    finally:
        loader.dispose()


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
        data = _parse_yaml(raw.decode("utf-8"))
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
    except (ValueError, OverflowError) as exc:
        msg = "invalid YAML: a value cannot be converted"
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
    except Exception as exc:  # one script must never break discovery
        _log_unexpected_error(script_id, exc)
        problem = "cannot load the script: unexpected error (details in the app log)"
    errors.append(ManifestError("", problem))
    return ScriptEntry(script_id, folder, None, tuple(errors), (folder / MANIFEST_FILE,))


def _log_unexpected_error(script_id: str, exc: Exception) -> None:
    """Log where loading failed without the exception message, which may quote the file."""
    frames = "".join(traceback.format_tb(exc.__traceback__))
    logger.error(
        "Loading script %s failed with %s; traceback (message omitted):\n%s",
        script_id,
        type(exc).__name__,
        frames,
    )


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
