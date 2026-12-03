"""prevent concurrent duplicate Calibre-Web uploads

Revision ID: f0a1b2c3d4e5
Revises: e8f0a1b2c3d4
Create Date: 2026-12-04
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "f0a1b2c3d4e5"
down_revision: Union[str, Sequence[str], None] = "e8f0a1b2c3d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "uq_calibre_web_upload_active_filename",
        "calibre_web_upload",
        ["connection_id", "filename"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'processing')"),
        postgresql_where=sa.text("status IN ('queued', 'processing')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_calibre_web_upload_active_filename",
        table_name="calibre_web_upload",
    )
