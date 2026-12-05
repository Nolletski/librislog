"""store the LibrisLog-managed CWNG Kobo shelf id

Revision ID: f8a0b1c2d3e4
Revises: f0a1b2c3d4e5
Create Date: 2026-12-05
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f8a0b1c2d3e4"
down_revision: Union[str, Sequence[str], None] = "f0a1b2c3d4e5"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "calibre_web_connection",
        sa.Column("kobo_shelf_id", sa.Integer(), nullable=True),
    )
    op.add_column(
        "calibre_web_connection",
        sa.Column("kobo_setup_completed", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade() -> None:
    op.drop_column("calibre_web_connection", "kobo_setup_completed")
    op.drop_column("calibre_web_connection", "kobo_shelf_id")
