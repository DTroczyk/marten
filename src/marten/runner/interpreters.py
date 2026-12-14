"""Choosing the program that runs a local script (spec §3, §11 "Interpreters")."""

from pathlib import Path

from marten.runner.errors import RunStartError


def interpreter_argv(command: Path) -> list[str]:
    """The argument list that runs the local script file ``command``.

    ``.py`` files run with ``uv run --no-project`` (PEP 723 dependencies are installed;
    a ``pyproject.toml`` in the scripts folder is ignored), ``.sh`` files
    with ``bash``. This is the one place that maps a script to its interpreter, so an
    optional ``run.interpreter`` can be added here later. Raises :class:`RunStartError` for
    any other extension.
    """
    match command.suffix:
        case ".py":
            return ["uv", "run", "--no-project", str(command)]
        case ".sh":
            return ["bash", str(command)]
        case suffix:
            msg = f"no interpreter for {suffix or 'files without an extension'!r}; use .py or .sh"
            raise RunStartError(msg)
