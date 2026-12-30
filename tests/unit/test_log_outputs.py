"""Tests for listing and opening the output files of a run."""

import io
import os
from pathlib import Path

import pytest

from marten.logs import outputs
from marten.logs.outputs import (
    MAX_PREVIEW_BYTES,
    NoPreviewError,
    NoPreviewReason,
    list_output_files,
    open_output_file,
    output_folder,
    read_preview,
)
from marten.logs.paths import run_folder

SCRIPT = "report"
RUN = 7


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    """The output folder of run 7 of ``report`` in a data directory at ``tmp_path``."""
    path = output_folder(tmp_path, SCRIPT, RUN)
    path.mkdir(parents=True)
    return path


def read(data_dir: Path, path: str) -> bytes | None:
    file = open_output_file(data_dir, SCRIPT, RUN, path)
    if file is None:
        return None
    with file:
        return file.read()


def test_output_folder_is_inside_the_run_folder(tmp_path: Path) -> None:
    assert output_folder(tmp_path, SCRIPT, RUN) == run_folder(tmp_path, SCRIPT, RUN) / "output"


def test_lists_files_and_subfolders_sorted(tmp_path: Path, folder: Path) -> None:
    (folder / "b.md").write_text("# B\n")
    (folder / "data").mkdir()
    (folder / "data" / "rows.csv").write_text("a,b\n")
    (folder / "a.bin").write_bytes(b"\x00" * 10)
    (folder / "empty").mkdir()

    listing = list_output_files(tmp_path, SCRIPT, RUN)

    assert not listing.truncated
    assert [(file.path, file.size, file.previewable) for file in listing.files] == [
        ("a.bin", 10, False),
        ("b.md", 4, True),
        ("data/rows.csv", 4, True),
    ]
    assert all(file.modified.tzinfo is not None for file in listing.files)


def test_large_text_files_are_not_previewable(tmp_path: Path, folder: Path) -> None:
    (folder / "big.TXT").write_bytes(b"x" * (MAX_PREVIEW_BYTES + 1))
    (folder / "fits.TXT").write_bytes(b"x" * MAX_PREVIEW_BYTES)
    files = list_output_files(tmp_path, SCRIPT, RUN).files
    assert [(file.path, file.previewable) for file in files] == [
        ("big.TXT", False),
        ("fits.TXT", True),
    ]


def test_missing_folder_has_no_files(tmp_path: Path) -> None:
    listing = list_output_files(tmp_path, SCRIPT, RUN)
    assert listing.files == []
    assert not listing.truncated


def test_listing_stops_at_the_limit(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outputs, "MAX_LISTED_FILES", 3)
    for index in range(5):
        (folder / f"{index}.txt").write_text("x")
    listing = list_output_files(tmp_path, SCRIPT, RUN)
    assert [file.path for file in listing.files] == ["0.txt", "1.txt", "2.txt"]
    assert listing.truncated


def test_exactly_the_limit_is_not_truncated(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outputs, "MAX_LISTED_FILES", 2)
    (folder / "a.txt").write_text("x")
    (folder / "b.txt").write_text("x")
    assert not list_output_files(tmp_path, SCRIPT, RUN).truncated


def test_symlinks_and_special_files_are_left_out(tmp_path: Path, folder: Path) -> None:
    secret = tmp_path / "secrets.env"
    secret.write_text("TOKEN=x\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "inside.txt").write_text("x")
    (folder / "link.txt").symlink_to(secret)
    (folder / "linked-folder").symlink_to(elsewhere)
    os.mkfifo(folder / "pipe.txt")
    (folder / "real.txt").write_text("ok")

    files = list_output_files(tmp_path, SCRIPT, RUN).files

    assert [file.path for file in files] == ["real.txt"]


def test_output_folder_through_a_symlink_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "config"
    elsewhere.mkdir()
    (elsewhere / "secrets.env").write_text("TOKEN=x\n")
    run = run_folder(tmp_path, SCRIPT, RUN)
    run.mkdir(parents=True)
    (run / "output").symlink_to(elsewhere)

    assert list_output_files(tmp_path, SCRIPT, RUN).files == []
    assert read(tmp_path, "secrets.env") is None


def test_run_folder_through_a_symlink_is_refused(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "output").mkdir(parents=True)
    (elsewhere / "output" / "a.txt").write_text("x")
    (tmp_path / "runs" / SCRIPT).mkdir(parents=True)
    run_folder(tmp_path, SCRIPT, RUN).symlink_to(elsewhere)

    assert list_output_files(tmp_path, SCRIPT, RUN).files == []
    assert read(tmp_path, "a.txt") is None


@pytest.mark.parametrize("script_id", ["..", "a/b", ""])
def test_odd_script_ids_are_refused(tmp_path: Path, script_id: str) -> None:
    assert list_output_files(tmp_path, script_id, RUN).files == []
    assert open_output_file(tmp_path, script_id, RUN, "a.txt") is None


def test_opens_files_and_files_in_subfolders(tmp_path: Path, folder: Path) -> None:
    (folder / "a.txt").write_text("top")
    (folder / "sub" / "deeper").mkdir(parents=True)
    (folder / "sub" / "deeper" / "b.json").write_text("{}")
    assert read(tmp_path, "a.txt") == b"top"
    assert read(tmp_path, "sub/deeper/b.json") == b"{}"


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/etc/passwd",
        "../log.txt",
        "sub/../a.txt",
        "./a.txt",
        "sub//b.txt",
        "sub\\b.txt",
        "a.txt\x00",
        "missing.txt",
        "sub",
    ],
)
def test_bad_paths_are_refused(tmp_path: Path, folder: Path, path: str) -> None:
    (folder / "a.txt").write_text("x")
    (folder / "sub").mkdir()
    (folder / "sub" / "b.txt").write_text("x")
    run_folder(tmp_path, SCRIPT, RUN).joinpath("log.txt").write_text("log")
    assert read(tmp_path, path) is None


def test_symlinks_on_the_way_are_refused(tmp_path: Path, folder: Path) -> None:
    secret = tmp_path / "secrets.env"
    secret.write_text("TOKEN=x\n")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "inside.txt").write_text("x")
    (folder / "link.txt").symlink_to(secret)
    (folder / "linked").symlink_to(elsewhere)
    assert read(tmp_path, "link.txt") is None
    assert read(tmp_path, "linked/inside.txt") is None


def test_fifos_are_refused_without_blocking(tmp_path: Path, folder: Path) -> None:
    os.mkfifo(folder / "pipe.txt")
    assert read(tmp_path, "pipe.txt") is None


def test_preview_reads_utf8_text() -> None:
    assert read_preview(io.BytesIO("Zażółć\n".encode()), "notes.MD") == "Zażółć\n"


@pytest.mark.parametrize(
    ("data", "path", "reason"),
    [
        (b"text", "image.png", NoPreviewReason.NOT_TEXT),
        (b"text", "no-suffix", NoPreviewReason.NOT_TEXT),
        (b"\xff\xfe", "broken.txt", NoPreviewReason.NOT_TEXT),
        (b"x" * (MAX_PREVIEW_BYTES + 1), "big.txt", NoPreviewReason.TOO_LARGE),
    ],
)
def test_files_without_a_preview(data: bytes, path: str, reason: NoPreviewReason) -> None:
    with pytest.raises(NoPreviewError) as caught:
        read_preview(io.BytesIO(data), path)
    assert caught.value.reason is reason


def test_names_that_are_not_utf8_are_left_out(tmp_path: Path, folder: Path) -> None:
    raw = os.fsencode(folder)
    with open(raw + b"/\xff.txt", "wb") as file:
        file.write(b"x")
    os.mkdir(raw + b"/\xfe")
    with open(raw + b"/\xfe/inside.txt", "wb") as file:
        file.write(b"x")
    (folder / "ok.txt").write_text("x")
    assert [file.path for file in list_output_files(tmp_path, SCRIPT, RUN).files] == ["ok.txt"]
    assert read(tmp_path, os.fsdecode(b"\xff.txt")) is None


def test_the_first_files_by_path_are_listed(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outputs, "MAX_LISTED_FILES", 3)
    (folder / "z.txt").write_text("x")
    (folder / "a").mkdir()
    for index in range(4):
        (folder / "a" / f"{index}.txt").write_text("x")
    listing = list_output_files(tmp_path, SCRIPT, RUN)
    assert [file.path for file in listing.files] == ["a/0.txt", "a/1.txt", "a/2.txt"]
    assert listing.truncated


def test_huge_trees_are_read_only_in_part(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outputs, "MAX_VISITED_ENTRIES", 3)
    for index in range(3):
        (folder / f"empty-{index}").mkdir()
    (folder / "late.txt").write_text("x")
    listing = list_output_files(tmp_path, SCRIPT, RUN)
    assert listing.truncated
    assert len(listing.files) <= 1


def test_deeply_nested_folders_are_not_listed(
    tmp_path: Path, folder: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(outputs, "MAX_DEPTH", 1)
    (folder / "a" / "b").mkdir(parents=True)
    (folder / "a" / "one.txt").write_text("x")
    (folder / "a" / "b" / "two.txt").write_text("x")
    listing = list_output_files(tmp_path, SCRIPT, RUN)
    assert [file.path for file in listing.files] == ["a/one.txt"]
    assert listing.truncated
    assert read(tmp_path, "a/b/two.txt") == b"x"
