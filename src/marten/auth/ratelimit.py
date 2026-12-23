"""Login rate limiting, backed by the ``login_attempts`` table (spec §7).

Only failed attempts are recorded. A successful login does not clear earlier failures; they
simply expire with the window. The rule stays "at most 5 failures per 15 minutes per client"
without exceptions, also when several clients share one address (NAT, a proxy). A client is
its IPv4 address or, for IPv6, its /64 network (see :func:`rate_limit_key`), because one IPv6
host usually controls a whole /64 and could otherwise rotate through fresh addresses.

Attempts are checked one at a time through a :class:`LoginGate`. At most
:data:`MAX_WAITING_LOGINS` attempts may wait for their turn, at most one per client; any
further attempt is turned away at once instead of queueing without bound. A client that is
already rate-limited is answered before it queues, so it never takes a place in the
queue. There is deliberately no global ceiling on failures: it would let anyone lock the
owner out.
"""

import asyncio
import math
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from ipaddress import IPv6Address, IPv6Network, ip_address

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from marten.db.models import LoginAttempt

MAX_FAILED_ATTEMPTS = 5
WINDOW = timedelta(minutes=15)

IPV6_PREFIX_LENGTH = 64
"""IPv6 clients are limited per network of this prefix length (the usual end-site subnet)."""

MAX_WAITING_LOGINS = 4
"""Attempts that may wait while another one is checked; more get 429 straight away."""

LOGIN_BUSY_RETRY_AFTER = 3
"""``Retry-After`` seconds for an attempt turned away because too many are waiting."""


def rate_limit_key(client_ip: str) -> str:
    """Return the key under which failures of ``client_ip`` are counted.

    IPv4 addresses are used as they are, IPv4-mapped IPv6 addresses (``::ffff:192.0.2.1``)
    as their IPv4 address, and other IPv6 addresses as their /64 network
    (``2001:db8:1:2::/64``). A value that is not an IP address is used unchanged.
    """
    try:
        address = ip_address(client_ip)
    except ValueError:
        return client_ip
    if not isinstance(address, IPv6Address):
        return str(address)
    if address.ipv4_mapped is not None:
        return str(address.ipv4_mapped)
    host_bits = address.max_prefixlen - IPV6_PREFIX_LENGTH
    # Built from the integer value, so a zone index (``fe80::1%eth0``) is dropped.
    network = IPv6Network((int(address) >> host_bits << host_bits, IPV6_PREFIX_LENGTH))
    return str(network)


async def retry_after(session: AsyncSession, key: str, now: datetime) -> int | None:
    """Return seconds until client ``key`` may try again, or ``None`` when it may try now.

    The client is blocked while it has :data:`MAX_FAILED_ATTEMPTS` failures within
    :data:`WINDOW`; it may try again once the oldest of those leaves the window.
    """
    result = await session.execute(
        select(LoginAttempt.attempted_at)
        .where(LoginAttempt.client_ip == key, LoginAttempt.attempted_at > now - WINDOW)
        .order_by(LoginAttempt.attempted_at.desc())
        .limit(MAX_FAILED_ATTEMPTS)
    )
    recent = result.scalars().all()
    if len(recent) < MAX_FAILED_ATTEMPTS:
        return None
    remaining = recent[-1] + WINDOW - now
    return max(1, math.ceil(remaining.total_seconds()))


async def record_failure(session: AsyncSession, key: str, now: datetime) -> None:
    """Store a failed attempt of client ``key`` and drop expired attempts (not committed)."""
    session.add(LoginAttempt(client_ip=key, attempted_at=now))
    await session.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at <= now - WINDOW))


class LoginQueueFull(Exception):
    """Raised when a login attempt cannot queue: too many wait, or its client already has one."""


class LoginGate:
    """Lets login attempts through one at a time, with a bounded number waiting.

    One at a time keeps the rate limit check, the verification and the record of a failure
    from interleaving, and runs only one argon2 verification (64 MiB) at once. Each client
    (rate limit key) may have only one attempt waiting or in progress, so a single client
    cannot fill the queue and keep others out.
    """

    def __init__(self, max_waiting: int = MAX_WAITING_LOGINS) -> None:
        self._lock = asyncio.Lock()
        self._max_waiting = max_waiting
        self._waiting = 0
        self._clients: set[str] = set()

    @property
    def waiting(self) -> int:
        """Number of attempts currently waiting for their turn."""
        return self._waiting

    @asynccontextmanager
    async def turn(self, key: str) -> AsyncIterator[None]:
        """Wait for the turn of an attempt of client ``key``; hold it inside the block.

        Raises :class:`LoginQueueFull` at once when ``max_waiting`` attempts already wait or
        when ``key`` already has an attempt waiting or in progress. An attempt cancelled while
        waiting (the client went away) leaves the queue.
        """
        if key in self._clients or self._waiting >= self._max_waiting:
            raise LoginQueueFull
        self._clients.add(key)
        try:
            self._waiting += 1
            try:
                await self._lock.acquire()
            finally:
                self._waiting -= 1
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self._clients.discard(key)
