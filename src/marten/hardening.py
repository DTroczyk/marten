"""Protecting the app process from the scripts it runs as the same user."""

import ctypes
import logging
import os
import sys

PR_SET_DUMPABLE = 4
"""``prctl`` option from ``<linux/prctl.h>``."""

logger = logging.getLogger(__name__)


def make_process_undumpable() -> bool:
    """Mark the app process non-dumpable on Linux; return whether it worked.

    Scripts run as the app's user, so without this they could read the app's environment
    and memory (``/proc/<pid>/environ``, ``/proc/<pid>/mem``), which hold its secrets.
    A non-dumpable process's ``/proc`` files belong to root and it cannot be traced.
    Child processes are not affected: ``execve`` makes them dumpable again.
    Does nothing on other systems; a failure is logged as a warning.
    """
    if not sys.platform.startswith("linux"):
        return False
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        logger.warning(
            "Cannot protect the app process from scripts (prctl failed: %s); scripts "
            "running as the app user may read its environment",
            os.strerror(error),
        )
        return False
    return True
