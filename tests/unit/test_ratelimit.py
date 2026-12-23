"""Tests for the login rate limit key and the login gate."""

import asyncio

import pytest

from marten.auth.ratelimit import MAX_WAITING_LOGINS, LoginGate, LoginQueueFull, rate_limit_key


@pytest.mark.parametrize(
    ("client_ip", "key"),
    [
        ("203.0.113.5", "203.0.113.5"),
        ("2001:db8:1:2::1", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff:ffff:ffff:ffff", "2001:db8:1:2::/64"),
        ("2001:0db8:0001:0002:0000:0000:0000:0001", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("::ffff:198.51.100.7", "198.51.100.7"),
        ("fe80::1%eth0", "fe80::/64"),
        ("::1", "::/64"),
        ("unknown", "unknown"),
        ("testclient", "testclient"),
    ],
)
def test_rate_limit_key(client_ip: str, key: str) -> None:
    assert rate_limit_key(client_ip) == key


def test_longest_ipv6_key_fits_the_column() -> None:
    key = rate_limit_key("ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff")
    assert key == "ffff:ffff:ffff:ffff::/64"
    # login_attempts.client_ip is String(45), the longest textual IPv6 address.
    assert len(key) <= 45


HOLDER = "198.51.100.1"


async def wait_until_waiting(gate: LoginGate, count: int) -> None:
    for _ in range(100):
        if gate.waiting == count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {count} waiting, got {gate.waiting}")


async def hold_turn(gate: LoginGate, entered: list[str], key: str) -> None:
    async with gate.turn(key):
        entered.append(key)


async def assert_turned_away(gate: LoginGate, key: str) -> None:
    with pytest.raises(LoginQueueFull):
        async with gate.turn(key):
            pytest.fail("this turn must not start")


async def test_uncontended_turn_does_not_wait() -> None:
    gate = LoginGate()
    async with gate.turn(HOLDER):
        assert gate.waiting == 0
    async with gate.turn(HOLDER):
        pass


async def test_turns_run_in_order_and_full_queue_is_turned_away() -> None:
    gate = LoginGate()
    entered: list[str] = []
    keys = [f"203.0.113.{index}" for index in range(MAX_WAITING_LOGINS)]
    async with gate.turn(HOLDER):
        waiters = [asyncio.create_task(hold_turn(gate, entered, key)) for key in keys]
        await wait_until_waiting(gate, MAX_WAITING_LOGINS)
        await assert_turned_away(gate, "192.0.2.99")
        assert entered == []
    await asyncio.gather(*waiters)
    assert entered == keys
    assert gate.waiting == 0


async def test_one_attempt_per_client_in_progress_or_waiting() -> None:
    gate = LoginGate()
    entered: list[str] = []
    async with gate.turn(HOLDER):
        await assert_turned_away(gate, HOLDER)
        waiter = asyncio.create_task(hold_turn(gate, entered, "192.0.2.7"))
        await wait_until_waiting(gate, 1)
        await assert_turned_away(gate, "192.0.2.7")
        # Others still queue.
        other = asyncio.create_task(hold_turn(gate, entered, "192.0.2.8"))
        await wait_until_waiting(gate, 2)
    await asyncio.gather(waiter, other)
    assert entered == ["192.0.2.7", "192.0.2.8"]
    async with gate.turn(HOLDER):
        pass


async def test_cancelled_waiter_leaves_the_queue() -> None:
    gate = LoginGate(max_waiting=1)
    entered: list[str] = []
    async with gate.turn(HOLDER):
        waiter = asyncio.create_task(hold_turn(gate, entered, "192.0.2.7"))
        await wait_until_waiting(gate, 1)
        await assert_turned_away(gate, "192.0.2.8")
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.waiting == 0
        # The cancelled client may queue again.
        replacement = asyncio.create_task(hold_turn(gate, entered, "192.0.2.7"))
        await wait_until_waiting(gate, 1)
    await replacement
    assert entered == ["192.0.2.7"]
    assert gate.waiting == 0


async def test_cancelled_holder_releases_its_client_and_the_turn() -> None:
    gate = LoginGate()
    holding = asyncio.Event()

    async def hold_forever() -> None:
        async with gate.turn(HOLDER):
            holding.set()
            await asyncio.Event().wait()

    holder = asyncio.create_task(hold_forever())
    await holding.wait()
    holder.cancel()
    with pytest.raises(asyncio.CancelledError):
        await holder
    async with gate.turn(HOLDER):
        assert gate.waiting == 0


async def test_turn_is_released_when_the_body_fails() -> None:
    gate = LoginGate()
    with pytest.raises(RuntimeError):
        async with gate.turn(HOLDER):
            raise RuntimeError("boom")
    async with gate.turn(HOLDER):
        assert gate.waiting == 0
