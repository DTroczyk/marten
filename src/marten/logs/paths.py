"""Where runs keep their files: ``<DATA_DIR>/runs/<script-id>/<run-id>/`` (spec §2)."""

from pathlib import Path

RUNS_FOLDER = "runs"
"""Folder in ``DATA_DIR`` with one folder per script and run."""

LOG_FILENAME = "log.txt"
"""The log file inside a run's folder."""


def script_runs_folder(data_dir: Path, script_id: str) -> Path:
    """The folder holding every run of one script: ``<DATA_DIR>/runs/<script>``."""
    return data_dir / RUNS_FOLDER / script_id


def run_folder(data_dir: Path, script_id: str, run_id: int) -> Path:
    """The folder of one run: ``<DATA_DIR>/runs/<script>/<run>``."""
    return script_runs_folder(data_dir, script_id) / str(run_id)


def log_path(data_dir: Path, script_id: str, run_id: int) -> Path:
    """The log file of one run: ``<DATA_DIR>/runs/<script>/<run>/log.txt``."""
    return run_folder(data_dir, script_id, run_id) / LOG_FILENAME
