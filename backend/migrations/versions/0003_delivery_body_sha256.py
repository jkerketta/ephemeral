"""Add deliveries.body_sha256 (replay protection on the signed body, M2).

Revision ID: 0003_delivery_body_sha256
Revises: 0002_job_reason
"""
import sqlalchemy as sa
from alembic import op

revision = "0003_delivery_body_sha256"
down_revision = "0002_job_reason"
branch_labels = None
depends_on = None

INDEX = "uq_deliveries_body_sha256"


def upgrade() -> None:
    # Legacy installs get their deliveries table from create_all, which
    # already has the column and the index.
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("deliveries")}
    if "body_sha256" not in cols:
        with op.batch_alter_table("deliveries") as batch:
            batch.add_column(sa.Column("body_sha256", sa.String(64), nullable=True))
    indexes = {i["name"] for i in sa.inspect(bind).get_indexes("deliveries")}
    if INDEX not in indexes:
        # Unique but nullable: legacy rows (NULL) never collide.
        op.create_index(INDEX, "deliveries", ["body_sha256"], unique=True)


def downgrade() -> None:
    op.drop_index(INDEX, table_name="deliveries")
    with op.batch_alter_table("deliveries") as batch:
        batch.drop_column("body_sha256")
