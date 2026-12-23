"""Marten: a self-hosted web panel for running, scheduling and logging scripts."""

import warnings
from importlib.metadata import version

# asyncssh still references DSA when it is imported; Marten never uses DSA keys. Without this
# filter every start, `hash-password` and healthcheck prints cryptography's deprecation
# warning. It is set here, before anything imports asyncssh, so that it also applies to the
# app imported by uvicorn's reloader. The warning is a CryptographyDeprecationWarning (a
# UserWarning); it is matched by message and by the asyncssh module that triggers it, so the
# filter does not have to import cryptography and nothing else is silenced.
warnings.filterwarnings(
    "ignore", message="DSA is deprecated", category=UserWarning, module=r"asyncssh\."
)

__version__ = version("marten")
