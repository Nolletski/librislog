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
    bind = op.get_bind()
    duplicate = bind.execute(
        sa.text(
            "SELECT connection_id, filename, COUNT(*) AS active_count "
            "FROM calibre_web_upload "
            "WHERE status IN ('queued', 'processing', 'needs_match') "
            "GROUP BY connection_id, filename HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "Cannot add the active Calibre-Web upload uniqueness index: "
            "duplicate queued/processing filenames already exist. "
            "Reconcile those uploads manually before retrying the migration."
        )

    duplicate_format = bind.execute(
        sa.text(
            "SELECT connection_id, librislog_book_id, file_format, COUNT(*) AS active_count "
            "FROM calibre_web_upload "
            "WHERE status IN ('queued', 'processing', 'needs_match') "
            "GROUP BY connection_id, librislog_book_id, file_format "
            "HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate_format is not None:
        raise RuntimeError(
            "Cannot add the active Calibre-Web book-format uniqueness index: "
            "duplicate queued/processing formats already exist for a LibrisLog book. "
            "Reconcile those uploads manually before retrying the migration."
        )

    op.create_index(
        "uq_calibre_web_upload_active_filename",
        "calibre_web_upload",
        ["connection_id", "filename"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'processing', 'needs_match')"),
        postgresql_where=sa.text("status IN ('queued', 'processing', 'needs_match')"),
    )
    op.create_index(
        "uq_calibre_web_upload_active_book_format",
        "calibre_web_upload",
        ["connection_id", "librislog_book_id", "file_format"],
        unique=True,
        sqlite_where=sa.text("status IN ('queued', 'processing', 'needs_match')"),
        postgresql_where=sa.text("status IN ('queued', 'processing', 'needs_match')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_calibre_web_upload_active_book_format",
        table_name="calibre_web_upload",
    )
    op.drop_index(
        "uq_calibre_web_upload_active_filename",
        table_name="calibre_web_upload",
    )
