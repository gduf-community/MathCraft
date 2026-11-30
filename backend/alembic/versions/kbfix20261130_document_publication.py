"""Preserve original names and add source ranges to simplified chunks."""

import sqlalchemy as sa
from alembic import op

revision = "kbfix20261130"
down_revision = "w8d9e0f12345"
branch_labels = None
depends_on = None

_RANGE_FIELDS = (
    "original_paragraph_start", "original_paragraph_end", "original_page_start", "original_page_end",
)


def upgrade() -> None:
    """Backfill original names and withdraw legacy OCR indexes without usable locations."""
    op.add_column("documents", sa.Column("original_name", sa.String(255)))
    op.add_column("documents", sa.Column("original_sha256", sa.String(64)))
    op.add_column("document_chunks", sa.Column("original_source_version", sa.String(40)))
    for field in _RANGE_FIELDS:
        op.add_column("document_chunks", sa.Column(field, sa.Integer()))
    op.execute("""
        UPDATE documents SET original_name = CASE
            WHEN format = 'MD' AND (is_scanned = 1 OR text_source = 'ocr'
                OR storage_path LIKE '%/' || id || '_simplified.md'
                OR storage_path LIKE '%/' || id || '_src_%.md')
            THEN CASE WHEN substr(name, -length('_知识点简化版.md')) = '_知识点简化版.md'
                 THEN substr(name, 1, length(name) - length('_知识点简化版.md')) || '.pdf'
                 WHEN lower(substr(name, -3)) = '.md'
                 THEN substr(name, 1, length(name) - 3) || '.pdf'
                 ELSE name || '.pdf' END
            ELSE name END
    """)
    op.execute("""
        UPDATE document_chunks SET has_original = 0
        WHERE source_version = 'legacy' AND page IS NULL AND paragraph IS NULL
            AND document_id IN (SELECT id FROM documents WHERE is_scanned = 1 OR text_source = 'ocr')
    """)
    op.execute("""
        UPDATE documents SET original_version = NULL,
            original_error = '旧 OCR 索引缺少原文定位，请重新解析',
            chunk_count = (
                SELECT count(*) FROM document_chunks c WHERE c.document_id = documents.id
                AND c.source_version = documents.simplified_version AND c.has_simplified = 1
            )
        WHERE original_version = 'legacy' AND (is_scanned = 1 OR text_source = 'ocr')
            AND NOT EXISTS (SELECT 1 FROM document_chunks c WHERE c.document_id = documents.id
                AND c.source_version = 'legacy' AND c.has_original = 1)
    """)


def downgrade() -> None:
    """Drop source ranges and upload identity fields."""
    for field in (*_RANGE_FIELDS, "original_source_version"):
        op.drop_column("document_chunks", field)
    op.drop_column("documents", "original_sha256")
    op.drop_column("documents", "original_name")
