"""Argon2 password hashing and verification."""

import asyncio

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError


def hash_password(password: str) -> str:
    """Return an argon2id hash of ``password`` with the library's recommended parameters."""
    return PasswordHasher().hash(password)


def _verify(password_hash: str, password: str) -> bool:
    try:
        return PasswordHasher().verify(password_hash, password)
    except (VerificationError, InvalidHashError):
        return False


async def verify_password(password_hash: str, password: str) -> bool:
    """Return whether ``password`` matches ``password_hash``.

    The check is CPU-heavy, so it runs in a worker thread. It always runs, also for empty
    input, so a response time does not reveal anything about the submitted value.

    When the caller is cancelled, the cancellation waits until the worker thread finishes,
    so a caller holding a lock (one verification at a time) keeps it while argon2 still runs.
    """
    check = asyncio.ensure_future(asyncio.to_thread(_verify, password_hash, password))
    try:
        return await asyncio.shield(check)
    except asyncio.CancelledError:
        await _wait_through_cancellation(check)
        raise


async def _wait_through_cancellation(task: asyncio.Future[bool]) -> None:
    """Wait until ``task`` is done, also when this wait is cancelled again meanwhile."""
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            continue
    if not task.cancelled():
        task.exception()  # retrieved, so an error in the abandoned check is not reported
