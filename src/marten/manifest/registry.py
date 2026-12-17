"""The current set of scripts, reloaded when manifests or command files change."""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from types import TracebackType
from typing import Self

from marten.manifest.discovery import (
    ScriptEntry,
    Signature,
    discover_scripts,
    extend_signature,
    scan_signature,
)

DEFAULT_POLL_INTERVAL = 5.0
"""Seconds between checks of the scripts folder for changes."""

Subscriber = Callable[[], Awaitable[None]]
"""Async callback invoked after every reload."""

logger = logging.getLogger(__name__)


class ManifestRegistry:
    """Holds the discovered scripts and keeps them in sync with the scripts folder.

    Use it as an async context manager (or call :meth:`start` and :meth:`stop`): it loads
    the scripts, then polls for changes every ``poll_interval`` seconds.
    """

    def __init__(
        self,
        scripts_dir: Path,
        host_names: Collection[str],
        *,
        poll_interval: float = DEFAULT_POLL_INTERVAL,
    ) -> None:
        self._scripts_dir = scripts_dir
        self._host_names = frozenset(host_names)
        self._poll_interval = poll_interval
        self._entries: tuple[ScriptEntry, ...] = ()
        self._signature: Signature | None = None
        self._subscribers: list[Subscriber] = []
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None

    @property
    def entries(self) -> tuple[ScriptEntry, ...]:
        """All discovered scripts, valid or not, sorted by id."""
        return self._entries

    def get(self, script_id: str) -> ScriptEntry | None:
        """The script with this id, or ``None``."""
        return next((entry for entry in self._entries if entry.id == script_id), None)

    def subscribe(self, callback: Subscriber) -> None:
        """Call ``callback`` after every reload; its errors are logged, not raised."""
        self._subscribers.append(callback)

    def unsubscribe(self, callback: Subscriber) -> None:
        """Stop calling ``callback``; does nothing if it is not subscribed."""
        if callback in self._subscribers:
            self._subscribers.remove(callback)

    async def reload(self) -> None:
        """Scan the scripts folder again and notify subscribers.

        The signature is taken before the scan: a change made during the scan causes one
        more reload instead of being missed. A scan that fails keeps the previous signature,
        so the next check retries it instead of keeping a stale script list.
        """
        async with self._lock:
            previous = self._signature
            try:
                self._signature = await asyncio.to_thread(
                    scan_signature, self._scripts_dir, _watched_files(self._entries)
                )
                entries = await asyncio.to_thread(
                    discover_scripts, self._scripts_dir, self._host_names
                )
            except BaseException:
                self._signature = previous
                raise
            self._entries = tuple(entries)
            # Command files watched for the first time: the scan only checked they exist.
            self._signature = await asyncio.to_thread(
                extend_signature, self._signature, _watched_files(entries)
            )
        invalid = sum(1 for entry in entries if not entry.valid)
        logger.info("Loaded %d script(s), %d invalid", len(entries), invalid)
        for callback in list(self._subscribers):
            try:
                await callback()
            except Exception:
                logger.exception("Script reload subscriber failed")

    async def check_for_changes(self) -> bool:
        """Reload if any watched file changed since the last scan; return whether it did."""
        signature = await asyncio.to_thread(
            scan_signature, self._scripts_dir, _watched_files(self._entries)
        )
        if signature == self._signature:
            return False
        await self.reload()
        return True

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(self._poll_interval)
            try:
                await self.check_for_changes()
            except Exception:
                logger.exception("Checking the scripts folder for changes failed")

    async def start(self) -> None:
        """Load the scripts and start polling for changes."""
        await self.reload()
        self._task = asyncio.create_task(self._poll(), name="manifest-poll")

    async def stop(self) -> None:
        """Stop polling."""
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None

    async def __aenter__(self) -> Self:
        await self.start()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        await self.stop()


def _watched_files(entries: Collection[ScriptEntry]) -> list[Path]:
    return [path for entry in entries for path in entry.watched_files]
