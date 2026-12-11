"""Tests for argon2 password hashing."""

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
