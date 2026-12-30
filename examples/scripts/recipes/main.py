# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Example local script: lists the links passed in the ``links`` parameter.

It prints them and writes them to ``links.md`` in ``RUN_OUTPUT_DIR``, where the run page
shows the file with a preview, a "Copy" button and a download link.
"""

import os
from pathlib import Path

links = [line.strip() for line in os.environ.get("PARAM_LINKS", "").splitlines() if line.strip()]
print(f"Received {len(links)} link(s)")
for link in links:
    print(f"- {link}")

output = Path(os.environ["RUN_OUTPUT_DIR"]) / "links.md"
output.write_text("# Links\n\n" + "".join(f"- <{link}>\n" for link in links), encoding="utf-8")
print(f"Wrote {output.name}")
