"""Tests for discovering script folders and reading script.yaml files."""

import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest

from marten.manifest import discovery
from marten.manifest.discovery import (
    MAX_MANIFEST_BYTES,
    MAX_MANIFEST_NODES,
    ScriptEntry,
    discover_scripts,
    extend_signature,
    load_script,
    scan_signature,
)

VALID = "name: Demo\nrun:\n  target: local\n  command: main.py\n"
HOSTS = frozenset({"host"})
needs_non_root = pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")


def add_script(root: Path, script_id: str, manifest: str | bytes, command: bool = True) -> Path:
    """Create a script folder with ``script.yaml`` and, optionally, ``main.py``."""
    folder = root / script_id
    folder.mkdir(parents=True)
    path = folder / "script.yaml"
    if isinstance(manifest, bytes):
        path.write_bytes(manifest)
    else:
        path.write_text(manifest, encoding="utf-8")
    if command:
        (folder / "main.py").write_text("print('hi')\n")
    return folder


def by_id(entries: list[ScriptEntry]) -> dict[str, ScriptEntry]:
    return {entry.id: entry for entry in entries}


def messages(entry: ScriptEntry) -> str:
    return " | ".join(str(error) for error in entry.errors)


def test_discovers_valid_and_invalid_scripts(tmp_path: Path) -> None:
    add_script(tmp_path, "valid", VALID)
    add_script(tmp_path, "unknown-field", VALID + "colour: red\n")
    add_script(tmp_path, "broken_yaml", "name: [unclosed\n")
    (tmp_path / "no-manifest").mkdir()
    (tmp_path / "README.md").write_text("not a script")

    entries = discover_scripts(tmp_path, HOSTS)

    assert [e.id for e in entries] == ["broken_yaml", "unknown-field", "valid"]
    scripts = by_id(entries)
    assert scripts["valid"].valid
    assert scripts["valid"].errors == ()
    assert scripts["valid"].path == tmp_path / "valid"
    assert scripts["unknown-field"].manifest is None
    assert messages(scripts["unknown-field"]) == "colour: unknown field"
    assert not scripts["broken_yaml"].valid


def test_yaml_syntax_error_reports_line_and_column(tmp_path: Path) -> None:
    add_script(tmp_path, "broken", "name: Demo\nrun:\n  target: local\n   command: main.py\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "invalid YAML at line 4, column" in messages(entry)


@pytest.mark.parametrize("content", ["", "- a\n- b\n", "just text\n", "null\n"])
def test_top_level_must_be_a_mapping(tmp_path: Path, content: str) -> None:
    add_script(tmp_path, "demo", content)
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "must be a mapping" in messages(entry)


def test_non_utf8_file_is_reported(tmp_path: Path) -> None:
    add_script(tmp_path, "demo", b"name: \xff\xfe\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "not valid UTF-8" in messages(entry)


def test_oversized_file_is_reported(tmp_path: Path) -> None:
    add_script(tmp_path, "demo", VALID + "#" * MAX_MANIFEST_BYTES)
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "larger than 256 KiB" in messages(entry)


@needs_non_root
def test_unreadable_file_is_reported(tmp_path: Path) -> None:
    manifest = add_script(tmp_path, "demo", VALID) / "script.yaml"
    manifest.chmod(0)
    try:
        [entry] = discover_scripts(tmp_path, HOSTS)
    finally:
        manifest.chmod(0o644)
    assert "cannot read script.yaml" in messages(entry)


def test_python_tags_are_not_constructed(tmp_path: Path) -> None:
    add_script(tmp_path, "demo", "!!python/object/apply:os.system ['echo pwned']\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "invalid YAML" in messages(entry)


@pytest.mark.parametrize("folder", ["Upper", "with space", "dots.here"])
def test_invalid_folder_names_are_listed_with_an_error(tmp_path: Path, folder: str) -> None:
    add_script(tmp_path, folder, VALID)
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert entry.id == folder
    assert not entry.valid
    assert "is not a valid script id" in messages(entry)


def test_folder_symlinked_outside_scripts_dir_is_rejected(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    outside = add_script(tmp_path, "outside", VALID)
    (scripts / "linked").symlink_to(outside, target_is_directory=True)
    [entry] = discover_scripts(scripts, HOSTS)
    assert "resolves outside the scripts folder" in messages(entry)


def test_unknown_host_and_missing_command(tmp_path: Path) -> None:
    add_script(tmp_path, "remote", "name: R\nrun:\n  target: host\n  command: backup\n")
    add_script(tmp_path, "local", VALID, command=False)
    scripts = by_id(discover_scripts(tmp_path, frozenset()))
    assert "run.target: host 'host' is not configured" in messages(scripts["remote"])
    assert "run.command: file 'main.py' not found" in messages(scripts["local"])


def test_watched_files_include_the_local_command(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo", VALID, command=False)
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert entry.watched_files == (folder / "script.yaml", (folder / "main.py").resolve())


@pytest.mark.parametrize(
    "run",
    [
        "run: oops\n",
        "run:\n  target: host\n  command: x\n",
        "run:\n  target: local\n  command: 1\n",
        "run:\n  target: local\n  command: ../x.py\n",
    ],
)
def test_watched_files_without_a_local_command(tmp_path: Path, run: str) -> None:
    folder = add_script(tmp_path, "demo", f"name: Demo\n{run}")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert entry.watched_files == (folder / "script.yaml",)


def test_missing_scripts_dir_yields_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        assert discover_scripts(tmp_path / "missing", HOSTS) == []
    assert "does not exist" in caplog.text


def test_signature_changes_with_manifests(tmp_path: Path) -> None:
    empty = scan_signature(tmp_path)
    folder = add_script(tmp_path, "demo", VALID)
    added = scan_signature(tmp_path)
    assert added != empty
    (folder / "script.yaml").write_text(VALID + "description: longer\n")
    assert scan_signature(tmp_path) != added


def test_signature_tracks_extra_files(tmp_path: Path) -> None:
    extra = tmp_path / "demo" / "main.py"
    before = scan_signature(tmp_path, [extra])
    add_script(tmp_path, "demo", VALID)
    assert scan_signature(tmp_path, [extra]) != before
    assert scan_signature(tmp_path / "missing", [extra]) == ((str(extra), *_stat(extra)),)


def _stat(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return (stat.st_mtime_ns, stat.st_size)


def test_command_symlink_loop_is_reported(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo", VALID.replace("main.py", "loop.py"), command=False)
    (folder / "loop.py").symlink_to(folder / "loop.py")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "run.command: cannot be resolved" in messages(entry)
    assert entry.watched_files == (folder / "script.yaml",)


@needs_non_root
def test_command_in_unreadable_subfolder_is_reported(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo", VALID.replace("main.py", "sub/task.py"), command=False)
    (folder / "sub").mkdir()
    (folder / "sub" / "task.py").write_text("")
    (folder / "sub").chmod(0)
    try:
        [entry] = discover_scripts(tmp_path, HOSTS)
    finally:
        (folder / "sub").chmod(0o755)
    assert not entry.valid
    assert [e.location for e in entry.errors] == ["run.command"]


@needs_non_root
def test_unreadable_script_folder_does_not_hide_others(tmp_path: Path) -> None:
    add_script(tmp_path, "good", VALID)
    locked = add_script(tmp_path, "locked", VALID)
    locked.chmod(0)
    try:
        scripts = by_id(discover_scripts(tmp_path, HOSTS))
    finally:
        locked.chmod(0o755)
    assert scripts["good"].valid
    assert "cannot read" in messages(scripts["locked"])


def test_folder_symlink_loop_is_reported(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "loop").symlink_to(scripts / "loop")
    assert discover_scripts(scripts, HOSTS) == []


def test_load_script_reports_symlink_loop(tmp_path: Path) -> None:
    (tmp_path / "loop").symlink_to(tmp_path / "loop")
    entry = load_script(tmp_path / "loop", HOSTS, tmp_path.resolve())
    assert "symlink loop" in messages(entry)


def test_deeply_nested_yaml_is_reported(tmp_path: Path) -> None:
    add_script(tmp_path, "deep", "name: " + "[" * 5000 + "]" * 5000 + "\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert "nesting too deep" in messages(entry)


def test_manifest_symlinked_outside_scripts_dir_is_rejected(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    folder = scripts / "demo"
    folder.mkdir(parents=True)
    (folder / "main.py").write_text("")
    outside = tmp_path / "outside.yaml"
    outside.write_text(VALID)
    (folder / "script.yaml").symlink_to(outside)
    [entry] = discover_scripts(scripts, HOSTS)
    assert "script.yaml resolves outside the scripts folder" in messages(entry)


def test_extend_signature_adds_only_new_files(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo", VALID)
    base = scan_signature(tmp_path)
    extended = extend_signature(base, [folder / "main.py", folder / "script.yaml"])
    assert extended == scan_signature(tmp_path, [folder / "main.py"])


def test_load_script_reports_os_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def denied(*args: object) -> ScriptEntry:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr("marten.manifest.discovery._load_folder", denied)
    entry = load_script(tmp_path, HOSTS, tmp_path)
    assert messages(entry) == "cannot read the script folder: Permission denied"


@pytest.mark.parametrize(
    ("value", "line"),
    [("2023-02-29", 1), ("9" * 5000, 1)],
    ids=["impossible-date", "int-over-4300-digits"],
)
def test_unconvertible_value_is_reported_with_its_position(
    tmp_path: Path, value: str, line: int
) -> None:
    add_script(tmp_path, "bad", f"description: {value}\n" + VALID)
    add_script(tmp_path, "good", VALID)
    scripts = by_id(discover_scripts(tmp_path, HOSTS))
    assert scripts["good"].valid
    assert messages(scripts["bad"]).startswith(f"invalid YAML at line {line}, column 14:")
    assert "value cannot be converted" in messages(scripts["bad"])


def test_huge_timeout_is_a_validation_error(tmp_path: Path) -> None:
    add_script(tmp_path, "demo", VALID + "timeout: 99999999999999d\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert messages(entry) == "timeout: duration is too long; the maximum is 999999999d"


def alias_bomb(keys: int, copies: int) -> str:
    """A small manifest whose params alias one text param with ``keys`` unknown fields.

    Each copy reports every unknown field: without a limit, 2000 x 2000 gives 4 million
    validation errors (27 s and 5.8 GiB of memory, measured before the fix).
    """
    fields = "type: text, name: p, label: P, " + ", ".join(f"k{i}: 0" for i in range(keys))
    return VALID + f"x-base: &a {{{fields}}}\nparams: [{', '.join(['*a'] * copies)}]\n"


def test_alias_bomb_is_rejected_quickly(tmp_path: Path) -> None:
    manifest = alias_bomb(2000, 2000)
    assert len(manifest.encode()) < 32 * 1024
    add_script(tmp_path, "bomb", manifest)
    started = time.perf_counter()
    [entry] = discover_scripts(tmp_path, HOSTS)
    elapsed = time.perf_counter() - started
    assert messages(entry) == "script.yaml has more than 400,000 YAML nodes with aliases expanded"
    assert elapsed < 10, f"took {elapsed:.1f}s"


def test_aliases_within_the_limit_are_fine(tmp_path: Path) -> None:
    param = "{name: p, label: P, type: text}"
    add_script(tmp_path, "demo", VALID + f"x: &p {param}\nparams: [*p]\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert messages(entry) == "x: unknown field"


def test_node_limit_is_above_the_densest_alias_free_file() -> None:
    assert 2 * MAX_MANIFEST_NODES > 3 * MAX_MANIFEST_BYTES  # at most 1.5 nodes per byte


@pytest.mark.parametrize(
    ("item", "nodes_per_byte"),
    [("?", 1.5), ("a", 1.0)],
    ids=["flow-seq-of-empty-pairs", "flow-map-of-bare-keys"],
)
def test_alias_free_file_at_the_byte_cap_passes_the_node_check(
    tmp_path: Path, item: str, nodes_per_byte: float
) -> None:
    open_, close = ("[", "]") if item == "?" else ("{", "}")
    head = VALID + f"x: {open_}"
    count = (MAX_MANIFEST_BYTES - len(head) - 2) // 2
    manifest = head + ",".join([item] * count) + close + "\n"
    manifest += " " * (MAX_MANIFEST_BYTES - len(manifest))  # exactly at the byte cap
    assert len(manifest.encode()) == MAX_MANIFEST_BYTES
    nodes = 1 + 2 * count if item == "a" else 1 + 3 * count
    assert nodes > MAX_MANIFEST_BYTES * nodes_per_byte * 0.99
    add_script(tmp_path, "dense", manifest)
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert messages(entry) == "x: unknown field"


def test_recursive_alias_is_reported(tmp_path: Path) -> None:
    add_script(tmp_path, "demo", VALID + "x: &a [1, *a]\n")
    [entry] = discover_scripts(tmp_path, HOSTS)
    assert messages(entry) == "invalid YAML: an alias refers to a node that contains it"


def test_unexpected_error_in_one_script_does_not_break_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    add_script(tmp_path, "bad", VALID)
    add_script(tmp_path, "good", VALID)
    real_load_folder = discovery._load_folder
    secret = "token=" + "s3cr3t"  # built at run time, so the traceback source line lacks it

    def explode(folder: Path, *args: Any) -> ScriptEntry:
        if folder.name == "bad":
            raise KeyError(secret)
        return real_load_folder(folder, *args)

    monkeypatch.setattr(discovery, "_load_folder", explode)
    with caplog.at_level(logging.ERROR, logger="marten.manifest.discovery"):
        scripts = by_id(discover_scripts(tmp_path, HOSTS))
    assert scripts["good"].valid
    assert messages(scripts["bad"]) == (
        "cannot load the script: unexpected error (details in the app log)"
    )
    assert "Loading script bad failed with KeyError" in caplog.text
    assert "in explode" in caplog.text
    assert "s3cr3t" not in caplog.text
