"""Helpers for tests that start real processes."""

import asyncio
from pathlib import Path

POLL_INTERVAL = 0.05


def is_alive(pid: int) -> bool:
    """Whether ``pid`` is a live process; zombies (left when nothing reaps them) count as dead."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rpartition(")")[2].split()[0] != "Z"


async def wait_until_dead(pid: int, seconds: float = 5.0) -> bool:
    """Poll until ``pid`` is gone; return ``False`` if it is still alive after ``seconds``."""
    for _ in range(int(seconds / POLL_INTERVAL)):
        if not is_alive(pid):
            return True
        await asyncio.sleep(POLL_INTERVAL)
    return not is_alive(pid)
