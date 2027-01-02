"""Add Lambda sync progress, explicit Microsoft connection IDs and Graph budgets."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import ARRAY

revision = "d40af8956b31"
down_revision = "f7b3d1e9a204"
branch_labels = depends_on = None


def _rename_connection(old: str, new: str) -> None:
    # PostgreSQL updates the discovery index but keeps the original FK name.
    op.alter_column("sync_jobs", old, new_column_name=new)
    op.execute(f"ALTER TABLE sync_jobs RENAME CONSTRAINT sync_jobs_{old}_fkey TO sync_jobs_{new}_fkey")


def upgrade() -> None:
    _rename_connection("connection_id", "microsoft_connection_id")
    op.add_column("pages", sa.Column("source_modified_at", sa.DateTime(timezone=True)))
    op.add_column(
        "sync_jobs", sa.Column("completed_sections", ARRAY(sa.Integer), nullable=False, server_default="{}")
    )
    op.add_column("sync_jobs", sa.Column("latest_modified", sa.DateTime(timezone=True)))
    op.add_column("sync_jobs", sa.Column("generation", sa.Integer, nullable=False, server_default="0"))
    op.create_table(
        "graph_budgets",
        sa.Column(
            "microsoft_connection_id",
            sa.Integer,
            sa.ForeignKey("microsoft_connections.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("starts", ARRAY(sa.DateTime(timezone=True)), nullable=False, server_default="{}"),
        sa.Column("retry_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("graph_budgets")
    op.drop_column("sync_jobs", "generation")
    op.drop_column("sync_jobs", "latest_modified")
    op.drop_column("sync_jobs", "completed_sections")
    op.drop_column("pages", "source_modified_at")
    _rename_connection("microsoft_connection_id", "connection_id")
