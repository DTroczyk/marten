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


async def wait_until_waiting(gate: LoginGate, count: int) -> None:
    for _ in range(100):
        if gate.waiting == count:
            return
        await asyncio.sleep(0)
    raise AssertionError(f"expected {count} waiting, got {gate.waiting}")


async def hold_turn(gate: LoginGate, entered: list[int], index: int) -> None:
    async with gate.turn():
        entered.append(index)


async def test_uncontended_turn_does_not_wait() -> None:
    gate = LoginGate()
    async with gate.turn():
        assert gate.waiting == 0
    async with gate.turn():
        pass


async def test_turns_run_in_order_and_full_queue_is_turned_away() -> None:
    gate = LoginGate()
    entered: list[int] = []
    async with gate.turn():
        waiters = [
            asyncio.create_task(hold_turn(gate, entered, index))
            for index in range(MAX_WAITING_LOGINS)
        ]
        await wait_until_waiting(gate, MAX_WAITING_LOGINS)
        with pytest.raises(LoginQueueFull):
            async with gate.turn():
                pytest.fail("a turn beyond the queue cap must not start")
        assert entered == []
    await asyncio.gather(*waiters)
    assert entered == list(range(MAX_WAITING_LOGINS))
    assert gate.waiting == 0


async def test_cancelled_waiter_leaves_the_queue() -> None:
    gate = LoginGate(max_waiting=1)
    entered: list[int] = []
    async with gate.turn():
        waiter = asyncio.create_task(hold_turn(gate, entered, 0))
        await wait_until_waiting(gate, 1)
        with pytest.raises(LoginQueueFull):
            async with gate.turn():
                pass
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert gate.waiting == 0
        replacement = asyncio.create_task(hold_turn(gate, entered, 1))
        await wait_until_waiting(gate, 1)
    await replacement
    assert entered == [1]
    assert gate.waiting == 0


async def test_turn_is_released_when_the_body_fails() -> None:
    gate = LoginGate()
    with pytest.raises(RuntimeError):
        async with gate.turn():
            raise RuntimeError("boom")
    async with gate.turn():
        assert gate.waiting == 0
