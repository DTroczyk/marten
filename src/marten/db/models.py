"""SQLAlchemy models: runs, one-time scheduled runs and login attempts (spec §2, §3)."""

from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import JSON, Enum, ForeignKey, Index, Integer, MetaData, String, Text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from marten.db.types import UTCDateTime, utcnow

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
"""Deterministic constraint names, needed to alter constraints in later migrations."""

ENUM_LENGTH = 32
"""Width of status-like columns, leaving room for new values without widening the column."""


class RunStatus(StrEnum):
    """Lifecycle state of a run."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TIMED_OUT = "timed_out"
    SKIPPED = "skipped"
    INTERRUPTED = "interrupted"
    STOPPED = "stopped"


UNFINISHED_STATUSES = (RunStatus.RUNNING, RunStatus.QUEUED)
"""Statuses of runs that have not ended."""


class RunTrigger(StrEnum):
    """What started a run."""

    MANUAL = "manual"
    CRON = "cron"
    ONCE = "once"
    WEBHOOK = "webhook"


class ScheduledRunStatus(StrEnum):
    """State of a one-time scheduled run."""

    PENDING = "pending"
    STARTED = "started"
    CANCELLED = "cancelled"
    SKIPPED = "skipped"


def _enum_column_type(enum: type[StrEnum], name: str) -> Enum:
    """A portable enum column: VARCHAR with a CHECK constraint, storing the enum values."""
    return Enum(
        enum,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=ENUM_LENGTH,
        values_callable=lambda members: [member.value for member in members],
        validate_strings=True,
    )


class Base(DeclarativeBase):
    """Base class of all models."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class Run(Base):
    """One execution of a script, whatever triggered it."""

    __tablename__ = "runs"
    # Run ids appear in log paths and URLs, so they are never reused after a delete.
    __table_args__ = ({"sqlite_autoincrement": True},)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    script_id: Mapped[str] = mapped_column(String(255), index=True)
    trigger: Mapped[RunTrigger] = mapped_column(_enum_column_type(RunTrigger, "run_trigger"))
    target: Mapped[str] = mapped_column(String(255))
    status: Mapped[RunStatus] = mapped_column(_enum_column_type(RunStatus, "run_status"))
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    finished_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    duration_ms: Mapped[int | None] = mapped_column(Integer)


class ScheduledRun(Base):
    """A run planned once for a given time; becomes a :class:`Run` when it starts."""

    __tablename__ = "scheduled_runs"
    __table_args__ = (Index("ix_scheduled_runs_status_run_at", "status", "run_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    script_id: Mapped[str] = mapped_column(String(255), index=True)
    run_at: Mapped[datetime] = mapped_column(UTCDateTime)
    params: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    status: Mapped[ScheduledRunStatus] = mapped_column(
        _enum_column_type(ScheduledRunStatus, "scheduled_run_status"),
        default=ScheduledRunStatus.PENDING,
    )
    reason: Mapped[str | None] = mapped_column(Text)
    run_id: Mapped[int | None] = mapped_column(ForeignKey("runs.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class LoginAttempt(Base):
    """A failed login attempt, kept for rate limiting.

    ``client_ip`` holds the rate limit key of the client: an IP address or, for IPv6, its /64
    network (``auth.ratelimit.rate_limit_key``).
    """

    __tablename__ = "login_attempts"
    __table_args__ = (
        Index("ix_login_attempts_client_ip_attempted_at", "client_ip", "attempted_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client_ip: Mapped[str] = mapped_column(String(45))
    attempted_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
