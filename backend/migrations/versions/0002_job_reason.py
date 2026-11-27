"""Add jobs.reason (why a job was enqueued).

Revision ID: 0002_job_reason
Revises: 0001_baseline
"""
import sqlalchemy as sa
from alembic import op

revision = "0002_job_reason"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Legacy installs get their jobs table from create_all (already has it).
    cols = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("jobs")}
    if "reason" in cols:
        return
    with op.batch_alter_table("jobs") as batch:
        batch.add_column(sa.Column("reason", sa.String(32), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("jobs") as batch:
        batch.drop_column("reason")
