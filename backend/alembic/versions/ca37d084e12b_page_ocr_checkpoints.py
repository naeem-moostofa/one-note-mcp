"""Scope temporary OCR results to one OneNote page within a sync job."""

import sqlalchemy as sa
from alembic import op

revision = "ca37d084e12b"
down_revision = "8bf54e9cd261"
branch_labels = depends_on = None


def _rename_empty_table(old: str, new: str) -> None:
    # The rename holds an exclusive lock until commit. A failed check rolls it back.
    # Old rows have no page ID, and distinct pages can have identical digests on downgrade.
    op.rename_table(old, new)
    op.execute(f"""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM {new}) THEN
                RAISE EXCEPTION 'Finish outstanding OCR jobs before changing checkpoint scope';
            END IF;
        END $$;
    """)
    op.execute(f"ALTER TABLE {new} RENAME CONSTRAINT {old}_job_id_fkey TO {new}_job_id_fkey")
    op.drop_constraint(f"{old}_pkey", new, type_="primary")


def upgrade() -> None:
    table = "sync_ocr_checkpoints"
    _rename_empty_table("sync_ocr_cache", table)
    op.add_column(table, sa.Column("page_id", sa.Integer, nullable=False))
    op.create_foreign_key(f"{table}_page_id_fkey", table, "pages", ["page_id"], ["id"], ondelete="CASCADE")
    op.create_primary_key(f"{table}_pkey", table, ["job_id", "page_id", "digest"])


def downgrade() -> None:
    table = "sync_ocr_cache"
    _rename_empty_table("sync_ocr_checkpoints", table)
    op.drop_column(table, "page_id")
    op.create_primary_key(f"{table}_pkey", table, ["job_id", "digest"])
