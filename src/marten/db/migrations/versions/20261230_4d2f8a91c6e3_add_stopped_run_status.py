"""add the stopped run status

Revision ID: 4d2f8a91c6e3
Revises: 19bfa42868e9
Create Date: 2026-12-30 12:00:00.000000+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "4d2f8a91c6e3"
down_revision: str | None = "19bfa42868e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD_STATUSES = (
    "queued",
    "running",
    "succeeded",
    "failed",
    "timed_out",
    "skipped",
    "interrupted",
)
NEW_STATUSES = (*OLD_STATUSES, "stopped")


def _status_type(values: Sequence[str]) -> sa.Enum:
    """The ``runs.status`` column type allowing ``values`` (VARCHAR with a CHECK constraint)."""
    return sa.Enum(
        *values,
        name="run_status",
        native_enum=False,
        create_constraint=True,
        length=32,
    )


def _sqlite_run_sequence() -> int | None:
    """The last run id SQLite has handed out, or ``None`` (none yet, or not SQLite)."""
    bind = op.get_bind()
    if bind.dialect.name != "sqlite":
        return None
    query = sa.text("SELECT seq FROM sqlite_sequence WHERE name = 'runs'")
    seq = bind.execute(query).scalar()
    return int(seq) if seq is not None else None


def _restore_sqlite_run_sequence(previous: int | None) -> None:
    """Make SQLite continue run ids after ``previous`` once the table was rebuilt.

    The rebuilt table only knows the highest id still stored; ids of deleted newer runs
    must not be handed out again (they appear in log paths and URLs).
    """
    current = _sqlite_run_sequence()
    if previous is None or (current is not None and current >= previous):
        return
    bind = op.get_bind()
    bind.execute(sa.text("DELETE FROM sqlite_sequence WHERE name = 'runs'"))
    bind.execute(
        sa.text("INSERT INTO sqlite_sequence (name, seq) VALUES ('runs', :seq)"),
        {"seq": previous},
    )


def _change_status_values(old: Sequence[str], new: Sequence[str]) -> None:
    """Replace the CHECK constraint of ``runs.status``.

    SQLite rebuilds the table; it keeps AUTOINCREMENT and its sequence, so run ids are
    never reused.
    """
    sequence = _sqlite_run_sequence()
    with op.batch_alter_table("runs", table_kwargs={"sqlite_autoincrement": True}) as batch_op:
        batch_op.alter_column(
            "status",
            existing_type=_status_type(old),
            type_=_status_type(new),
            existing_nullable=False,
        )
    _restore_sqlite_run_sequence(sequence)


def upgrade() -> None:
    """Apply this revision."""
    _change_status_values(OLD_STATUSES, NEW_STATUSES)


def downgrade() -> None:
    """Revert this revision; stopped runs become interrupted."""
    runs = sa.table("runs", sa.column("status", sa.String(32)))
    op.execute(runs.update().where(runs.c.status == "stopped").values(status="interrupted"))
    _change_status_values(NEW_STATUSES, OLD_STATUSES)
