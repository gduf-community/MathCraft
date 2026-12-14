"""Publish separate document source versions and preserve ready legacy slices."""

import sqlalchemy as sa
from alembic import op

revision = "v7c8d9e01234"
down_revision = "t5a6b7c89012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Classify legacy OCR slices using the artifact they were indexed from."""
    op.add_column("documents", sa.Column("original_version", sa.String(40)))
    op.add_column("documents", sa.Column("simplified_version", sa.String(40)))
    op.add_column("documents", sa.Column("original_error", sa.Text()))
    op.add_column("documents", sa.Column("simplified_error", sa.Text()))
    with op.batch_alter_table("document_chunks") as batch:
        batch.add_column(sa.Column("source_version", sa.String(40), server_default="legacy",
                                   nullable=False))
        batch.add_column(sa.Column("has_original", sa.Boolean(), server_default="1",
                                   nullable=False))
        batch.add_column(sa.Column("has_simplified", sa.Boolean(), server_default="1",
                                   nullable=False))
        batch.add_column(sa.Column("page", sa.Integer()))
        batch.add_column(sa.Column("paragraph", sa.Integer()))
        batch.drop_constraint("uq_chunk_index", type_="unique")
        batch.create_unique_constraint(
            "uq_chunk_version_index", ["document_id", "source_version", "chunk_index"],
        )
    op.execute("""
        UPDATE document_chunks
        SET has_original = 0
        WHERE document_id IN (
            SELECT id FROM documents WHERE text_source = 'ocr' AND format = 'MD'
        )
    """)
    op.execute("""
        UPDATE document_chunks
        SET has_simplified = 0
        WHERE document_id IN (
            SELECT id FROM documents WHERE text_source = 'ocr' AND format = 'PDF'
        )
    """)
    op.execute("""
        UPDATE document_chunks SET has_original = 0, has_simplified = 0
        WHERE document_id IN (SELECT id FROM documents WHERE status != 'ready')
    """)
    op.execute("""
        UPDATE documents SET original_version = 'legacy'
        WHERE status = 'ready' AND EXISTS (
            SELECT 1 FROM document_chunks c
            WHERE c.document_id = documents.id AND c.has_original = 1
        )
    """)
    op.execute("""
        UPDATE documents SET simplified_version = 'legacy'
        WHERE status = 'ready' AND EXISTS (
            SELECT 1 FROM document_chunks c
            WHERE c.document_id = documents.id AND c.has_simplified = 1
        )
    """)


def downgrade() -> None:
    """Retain the most recent simplified source or the available original source."""
    op.execute("""
        DELETE FROM document_chunks
        WHERE EXISTS (
            SELECT 1 FROM documents d WHERE d.id = document_chunks.document_id
            AND document_chunks.source_version !=
                COALESCE(d.simplified_version, d.original_version, 'legacy')
        )
    """)
    op.execute("""
        DELETE FROM document_chunks_fts
        WHERE chunk_id NOT IN (SELECT id FROM document_chunks)
    """)
    op.execute("""
        UPDATE documents SET chunk_count = (
            SELECT count(*) FROM document_chunks c WHERE c.document_id = documents.id
        )
    """)
    with op.batch_alter_table("document_chunks") as batch:
        batch.drop_constraint("uq_chunk_version_index", type_="unique")
        batch.create_unique_constraint("uq_chunk_index", ["document_id", "chunk_index"])
        for name in ("source_version", "has_original", "has_simplified", "page", "paragraph"):
            batch.drop_column(name)
    for name in ("original_version", "simplified_version", "original_error", "simplified_error"):
        op.drop_column("documents", name)
