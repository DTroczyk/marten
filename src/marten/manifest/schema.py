"""JSON Schema of ``script.yaml`` for editors and docs: ``make schema``.

``run.target`` is published as a pattern only, because the configured hosts are not known
in advance; file checks of local commands are not expressible in the schema either.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from marten.manifest.model import ScriptManifest

JSON_SCHEMA_DIALECT = "https://json-schema.org/draft/2020-12/schema"


def manifest_json_schema() -> dict[str, Any]:
    """The JSON Schema of a ``script.yaml``."""
    return {"$schema": JSON_SCHEMA_DIALECT, **ScriptManifest.model_json_schema()}


def render_manifest_schema() -> str:
    """The schema as the text of ``docs/script-manifest.schema.json``."""
    return json.dumps(manifest_json_schema(), indent=2, ensure_ascii=False) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """Write the schema to the file given on the command line, or to stdout."""
    parser = argparse.ArgumentParser(description="Export the script.yaml JSON Schema")
    parser.add_argument("output", nargs="?", type=Path, help="file to write (default: stdout)")
    args = parser.parse_args(argv)
    text = render_manifest_schema()
    if args.output is None:
        sys.stdout.write(text)
    else:
        args.output.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
