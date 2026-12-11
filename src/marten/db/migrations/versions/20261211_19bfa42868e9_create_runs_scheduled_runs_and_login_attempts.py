"""create runs, scheduled runs and login attempts

Revision ID: 19bfa42868e9
Revises:
Create Date: 2026-12-11 13:13:23.424748+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "19bfa42868e9"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Apply this revision."""
    op.create_table(
        "runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("script_id", sa.String(length=255), nullable=False),
        sa.Column(
            "trigger",
            sa.Enum(
                "manual",
                "cron",
                "once",
                "webhook",
                name="run_trigger",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("target", sa.String(length=255), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "queued",
                "running",
                "succeeded",
                "failed",
                "timed_out",
                "skipped",
                "interrupted",
                name="run_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("exit_code", sa.Integer(), nullable=True),
        sa.Column("duration_ms", sa.Integer(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_runs")),
        sqlite_autoincrement=True,
    )
    op.create_index(op.f("ix_runs_script_id"), "runs", ["script_id"], unique=False)

    op.create_table(
        "scheduled_runs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("script_id", sa.String(length=255), nullable=False),
        sa.Column("run_at", sa.DateTime(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "pending",
                "started",
                "cancelled",
                "skipped",
                name="scheduled_run_status",
                native_enum=False,
                create_constraint=True,
                length=32,
            ),
            nullable=False,
        ),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("run_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["runs.id"],
            name=op.f("fk_scheduled_runs_run_id_runs"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_scheduled_runs")),
    )
    op.create_index(
        op.f("ix_scheduled_runs_script_id"), "scheduled_runs", ["script_id"], unique=False
    )
    op.create_index(
        "ix_scheduled_runs_status_run_at", "scheduled_runs", ["status", "run_at"], unique=False
    )

    op.create_table(
        "login_attempts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("client_ip", sa.String(length=45), nullable=False),
        sa.Column("attempted_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_login_attempts")),
    )
    op.create_index(
        "ix_login_attempts_client_ip_attempted_at",
        "login_attempts",
        ["client_ip", "attempted_at"],
        unique=False,
    )


def downgrade() -> None:
    """Revert this revision."""
    op.drop_index("ix_login_attempts_client_ip_attempted_at", table_name="login_attempts")
    op.drop_table("login_attempts")
    op.drop_index("ix_scheduled_runs_status_run_at", table_name="scheduled_runs")
    op.drop_index(op.f("ix_scheduled_runs_script_id"), table_name="scheduled_runs")
    op.drop_table("scheduled_runs")
    op.drop_index(op.f("ix_runs_script_id"), table_name="runs")
    op.drop_table("runs")
