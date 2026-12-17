"""Tests for the manifest registry: reloads and change detection."""

import asyncio
import os
from pathlib import Path

import pytest

from marten.manifest.discovery import ScriptEntry, discover_scripts
from marten.manifest.registry import ManifestRegistry

VALID = "name: Demo\nrun:\n  target: local\n  command: main.py\n"
TARGET = "marten.manifest.registry.discover_scripts"


def add_script(root: Path, script_id: str, command: bool = True) -> Path:
    folder = root / script_id
    folder.mkdir()
    (folder / "script.yaml").write_text(VALID)
    if command:
        (folder / "main.py").write_text("print('hi')\n")
    return folder


def bump_mtime(path: Path) -> None:
    """Move the modification time forward, so changes are seen on coarse file systems."""
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))


class Counter:
    """An async subscriber that counts its calls."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self) -> None:
        self.calls += 1


async def test_reload_loads_entries_and_notifies(tmp_path: Path) -> None:
    add_script(tmp_path, "demo")
    registry = ManifestRegistry(tmp_path, set())
    counter = Counter()
    registry.subscribe(counter)
    await registry.reload()
    assert [e.id for e in registry.entries] == ["demo"]
    assert registry.get("demo") is registry.entries[0]
    assert registry.get("missing") is None
    assert counter.calls == 1


async def test_unsubscribed_callback_is_not_called(tmp_path: Path) -> None:
    registry = ManifestRegistry(tmp_path, set())
    counter = Counter()
    registry.subscribe(counter)
    registry.unsubscribe(counter)
    registry.unsubscribe(counter)  # unsubscribing twice is harmless
    await registry.reload()
    assert counter.calls == 0


async def test_no_change_means_no_reload(tmp_path: Path) -> None:
    add_script(tmp_path, "demo")
    registry = ManifestRegistry(tmp_path, set())
    await registry.reload()
    assert await registry.check_for_changes() is False


async def test_detects_added_changed_and_removed_scripts(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo")
    registry = ManifestRegistry(tmp_path, set())
    counter = Counter()
    registry.subscribe(counter)
    await registry.reload()

    add_script(tmp_path, "second")
    assert await registry.check_for_changes() is True
    assert [e.id for e in registry.entries] == ["demo", "second"]

    (folder / "script.yaml").write_text(VALID + "colour: red\n")
    bump_mtime(folder / "script.yaml")
    assert await registry.check_for_changes() is True
    demo = registry.get("demo")
    assert demo is not None
    assert not demo.valid

    (tmp_path / "second" / "script.yaml").unlink()
    assert await registry.check_for_changes() is True
    assert [e.id for e in registry.entries] == ["demo"]
    assert counter.calls == 4


async def test_creating_the_missing_command_file_revalidates(tmp_path: Path) -> None:
    folder = add_script(tmp_path, "demo", command=False)
    registry = ManifestRegistry(tmp_path, set())
    await registry.reload()
    assert registry.entries[0].valid is False

    (folder / "main.py").write_text("print('hi')\n")
    assert await registry.check_for_changes() is True
    assert registry.entries[0].valid is True


async def test_host_names_are_used_for_validation(tmp_path: Path) -> None:
    folder = tmp_path / "remote"
    folder.mkdir()
    (folder / "script.yaml").write_text("name: R\nrun:\n  target: host\n  command: backup\n")
    without = ManifestRegistry(tmp_path, set())
    with_host = ManifestRegistry(tmp_path, {"host"})
    await without.reload()
    await with_host.reload()
    assert without.entries[0].valid is False
    assert with_host.entries[0].valid is True


async def test_failing_subscriber_does_not_stop_others(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    registry = ManifestRegistry(tmp_path, set())
    counter = Counter()

    async def broken() -> None:
        raise RuntimeError("boom")

    registry.subscribe(broken)
    registry.subscribe(counter)
    await registry.reload()
    assert counter.calls == 1
    assert "subscriber failed" in caplog.text


async def test_polling_picks_up_changes(tmp_path: Path) -> None:
    async with ManifestRegistry(tmp_path, set(), poll_interval=0.01) as registry:
        reloaded = asyncio.Event()

        async def on_reload() -> None:
            reloaded.set()

        registry.subscribe(on_reload)
        add_script(tmp_path, "demo")
        await asyncio.wait_for(reloaded.wait(), timeout=5)
        assert [e.id for e in registry.entries] == ["demo"]


async def test_polling_survives_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    registry = ManifestRegistry(tmp_path, set(), poll_interval=0.01)
    failed = asyncio.Event()

    async def failing_check() -> bool:
        failed.set()
        raise OSError("disk gone")

    await registry.start()
    monkeypatch.setattr(registry, "check_for_changes", failing_check)
    await asyncio.wait_for(failed.wait(), timeout=5)
    await asyncio.sleep(0.05)
    await registry.stop()
    assert "Checking the scripts folder for changes failed" in caplog.text


async def test_stop_without_start_is_harmless(tmp_path: Path) -> None:
    await ManifestRegistry(tmp_path, set()).stop()


async def test_change_during_scan_is_not_missed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = add_script(tmp_path, "demo")
    registry = ManifestRegistry(tmp_path, set())
    await registry.reload()
    real_discover = discover_scripts

    def discover_then_edit(scripts_dir: Path, host_names: frozenset[str]) -> list[ScriptEntry]:
        entries = real_discover(scripts_dir, host_names)
        (folder / "script.yaml").write_text(VALID + "colour: red\n")
        bump_mtime(folder / "script.yaml")
        return entries

    monkeypatch.setattr(TARGET, discover_then_edit)
    await registry.reload()
    assert registry.entries[0].valid
    monkeypatch.undo()
    assert await registry.check_for_changes() is True
    assert not registry.entries[0].valid
    assert await registry.check_for_changes() is False


async def test_failed_scan_is_retried_on_the_next_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_script(tmp_path, "demo")
    registry = ManifestRegistry(tmp_path, set())
    await registry.reload()
    add_script(tmp_path, "other")

    def broken(scripts_dir: Path, host_names: frozenset[str]) -> list[ScriptEntry]:
        raise OSError("disk gone")

    monkeypatch.setattr(TARGET, broken)
    with pytest.raises(OSError, match="disk gone"):
        await registry.check_for_changes()
    assert [e.id for e in registry.entries] == ["demo"]
    monkeypatch.undo()
    assert await registry.check_for_changes() is True
    assert [e.id for e in registry.entries] == ["demo", "other"]
    assert await registry.check_for_changes() is False
