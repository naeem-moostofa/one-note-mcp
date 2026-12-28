"""Add a job fencing token, page checkpoints, OCR cache and shared Graph limits."""

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import ARRAY

from alembic import op

revision = "9a5d1718e652"
down_revision = "f7b3d1e9a204"
branch_labels = depends_on = None


def upgrade():
    op.add_column("pages", sa.Column("source_modified_at", sa.DateTime(timezone=True)))
    op.add_column(
        "sync_jobs", sa.Column("completed_sections", ARRAY(sa.Integer), nullable=False, server_default="{}")
    )
    op.add_column("sync_jobs", sa.Column("latest_modified", sa.DateTime(timezone=True)))
    op.add_column("sync_jobs", sa.Column("generation", sa.Integer, nullable=False, server_default="0"))
    op.create_table(
        "graph_budgets",
        sa.Column(
            "connection_id",
            sa.Integer,
            sa.ForeignKey("microsoft_connections.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("starts", ARRAY(sa.DateTime(timezone=True)), nullable=False, server_default="{}"),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "sync_ocr_cache",
        sa.Column("job_id", sa.Integer, sa.ForeignKey("sync_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("result", sa.Text, nullable=False),
    )


def downgrade():
    op.drop_table("sync_ocr_cache")
    op.drop_table("graph_budgets")
    op.drop_column("sync_jobs", "completed_sections")
    op.drop_column("sync_jobs", "latest_modified")
    op.drop_column("sync_jobs", "generation")
    op.drop_column("pages", "source_modified_at")
