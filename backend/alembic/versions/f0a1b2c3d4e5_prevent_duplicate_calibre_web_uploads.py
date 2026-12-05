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

ACTIVE_UPLOAD_STATUSES = "('queued', 'processing', 'needs_match')"


def upgrade() -> None:
    bind = op.get_bind()
    duplicate_filename = bind.execute(
        sa.text(
            "SELECT connection_id, filename, COUNT(*) AS active_count "
            "FROM calibre_web_upload "
            f"WHERE status IN {ACTIVE_UPLOAD_STATUSES} "
            "GROUP BY connection_id, filename HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate_filename is not None:
        raise RuntimeError(
            "Cannot add the active Calibre-Web filename uniqueness index: "
            "duplicate queued, processing or unmatched filenames already exist. "
            "Reconcile those uploads manually before retrying the migration."
        )

    duplicate_book = bind.execute(
        sa.text(
            "SELECT connection_id, librislog_book_id, COUNT(*) AS active_count "
            "FROM calibre_web_upload "
            f"WHERE status IN {ACTIVE_UPLOAD_STATUSES} "
            "GROUP BY connection_id, librislog_book_id "
            "HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate_book is not None:
        raise RuntimeError(
            "Cannot add the active Calibre-Web per-book upload uniqueness index: "
            "multiple queued, processing or unmatched uploads already exist for a LibrisLog book. "
            "Reconcile those uploads manually before retrying the migration."
        )

    op.create_index(
        "uq_calibre_web_upload_active_filename",
        "calibre_web_upload",
        ["connection_id", "filename"],
        unique=True,
        sqlite_where=sa.text(f"status IN {ACTIVE_UPLOAD_STATUSES}"),
        postgresql_where=sa.text(f"status IN {ACTIVE_UPLOAD_STATUSES}"),
    )
    op.create_index(
        "uq_calibre_web_upload_active_book",
        "calibre_web_upload",
        ["connection_id", "librislog_book_id"],
        unique=True,
        sqlite_where=sa.text(f"status IN {ACTIVE_UPLOAD_STATUSES}"),
        postgresql_where=sa.text(f"status IN {ACTIVE_UPLOAD_STATUSES}"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_calibre_web_upload_active_book",
        table_name="calibre_web_upload",
    )
    op.drop_index(
        "uq_calibre_web_upload_active_filename",
        table_name="calibre_web_upload",
    )
