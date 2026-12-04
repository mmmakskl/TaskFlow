"""Add task priority for the Mini App schedule and task cards."""

import sqlalchemy as sa

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "tasks",
        sa.Column("priority", sa.String(6), nullable=False, server_default="MEDIUM"),
        schema="taskflow",
    )
    op.create_check_constraint(
        "ck_tasks_priority",
        "tasks",
        "priority IN ('LOW','MEDIUM','HIGH')",
        schema="taskflow",
    )


def downgrade() -> None:
    connection = op.get_bind()
    changed = connection.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM taskflow.tasks WHERE priority <> 'MEDIUM')")
    ).scalar()
    if changed:
        raise RuntimeError("Cannot downgrade: non-default task priorities would be lost")
    op.drop_constraint("ck_tasks_priority", "tasks", schema="taskflow", type_="check")
    op.drop_column("tasks", "priority", schema="taskflow")
