"""Tests for argon2 password hashing."""

import asyncio
import threading

import pytest

from marten.auth import passwords
from marten.auth.passwords import hash_password, verify_password


async def test_hash_verifies_only_the_right_password() -> None:
    password_hash = hash_password("s3cret")
    assert password_hash.startswith("$argon2id$")
    assert await verify_password(password_hash, "s3cret")
    assert not await verify_password(password_hash, "s3cret ")
    assert not await verify_password(password_hash, "")


def test_hashes_are_salted() -> None:
    assert hash_password("same") != hash_password("same")


async def test_invalid_hash_never_verifies() -> None:
    assert not await verify_password("not-a-hash", "anything")
    assert not await verify_password("$argon2id$v=19$m=8,t=1,p=1$broken", "anything")


async def test_cancelled_verification_waits_for_the_worker_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = threading.Event()
    release = threading.Event()

    def slow_verify(_password_hash: str, _password: str) -> bool:
        started.set()
        release.wait(timeout=10)
        return False

    monkeypatch.setattr(passwords, "_verify", slow_verify)
    task = asyncio.create_task(verify_password("hash", "password"))
    await asyncio.to_thread(started.wait, 10)
    task.cancel()
    for _ in range(20):
        await asyncio.sleep(0.005)
    # Cancelled twice: the task still waits for argon2 to finish in its thread.
    task.cancel()
    await asyncio.sleep(0.01)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
