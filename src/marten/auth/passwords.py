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
    """
    return await asyncio.to_thread(_verify, password_hash, password)
