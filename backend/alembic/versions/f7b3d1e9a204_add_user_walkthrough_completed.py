"""add users.walkthrough_completed

Revision ID: f7b3d1e9a204
Revises: e5a7c9b1d3f2
Create Date: 2026-08-10

Existing rows back-fill to false via the server default, so current users see the
MCP walkthrough once and never again (the gate flips the flag as it fires).
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "f7b3d1e9a204"
down_revision: Union[str, Sequence[str], None] = "e5a7c9b1d3f2"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column(
            "walkthrough_completed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )


def downgrade() -> None:
    op.drop_column("users", "walkthrough_completed")
