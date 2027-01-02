"""Name the Microsoft connection referenced by sync jobs and Graph budgets."""

from alembic import op

revision = "8bf54e9cd261"
down_revision = "9a5d1718e652"
branch_labels = depends_on = None


def _rename(old: str, new: str) -> None:
    for table in ("sync_jobs", "graph_budgets"):
        # PostgreSQL updates the index definitions but keeps the old constraint names.
        op.alter_column(table, old, new_column_name=new)
        op.execute(f"ALTER TABLE {table} RENAME CONSTRAINT {table}_{old}_fkey TO {table}_{new}_fkey")


def upgrade() -> None:
    _rename("connection_id", "microsoft_connection_id")


def downgrade() -> None:
    _rename("microsoft_connection_id", "connection_id")
