"""Login rate limiting per client IP, backed by the ``login_attempts`` table (spec §7).

Only failed attempts are recorded. A successful login does not clear earlier failures; they
simply expire with the window. The rule stays "at most 5 failures per 15 minutes per IP"
without exceptions, also when several clients share one address (NAT, a proxy).
"""

import math
from datetime import datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from marten.db.models import LoginAttempt

MAX_FAILED_ATTEMPTS = 5
WINDOW = timedelta(minutes=15)


async def retry_after(session: AsyncSession, client_ip: str, now: datetime) -> int | None:
    """Return seconds until ``client_ip`` may try again, or ``None`` when it may try now.

    The client is blocked while it has :data:`MAX_FAILED_ATTEMPTS` failures within
    :data:`WINDOW`; it may try again once the oldest of those leaves the window.
    """
    result = await session.execute(
        select(LoginAttempt.attempted_at)
        .where(LoginAttempt.client_ip == client_ip, LoginAttempt.attempted_at > now - WINDOW)
        .order_by(LoginAttempt.attempted_at.desc())
        .limit(MAX_FAILED_ATTEMPTS)
    )
    recent = result.scalars().all()
    if len(recent) < MAX_FAILED_ATTEMPTS:
        return None
    remaining = recent[-1] + WINDOW - now
    return max(1, math.ceil(remaining.total_seconds()))


async def record_failure(session: AsyncSession, client_ip: str, now: datetime) -> None:
    """Store a failed attempt and delete attempts that have left the window (not committed)."""
    session.add(LoginAttempt(client_ip=client_ip, attempted_at=now))
    await session.execute(delete(LoginAttempt).where(LoginAttempt.attempted_at <= now - WINDOW))
