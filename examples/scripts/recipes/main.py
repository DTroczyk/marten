# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Example local script: prints the links passed in the ``links`` parameter."""

import os

links = [line.strip() for line in os.environ.get("PARAM_LINKS", "").splitlines() if line.strip()]
print(f"Received {len(links)} link(s)")
for link in links:
    print(f"- {link}")
