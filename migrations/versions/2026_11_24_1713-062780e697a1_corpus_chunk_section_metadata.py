"""corpus chunk section metadata

Adds the chunk fields from the plan's chunking strategy (task 1.2):
``section_key`` (required), ``as_of`` (the source's own as-of date, e.g. the
expense ratio's; kept out of the text and the hash) and ``source_fields`` (the
JSON paths a chunk was built from).

``chunk_id`` loses its uuid4 default in the model only (no DDL): the chunker
always sets the deterministic id from arch §5.3.

Revision ID: 062780e697a1
Revises: 5161d253bf8e
Create Date: 2026-11-24 17:13:31.195856

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "062780e697a1"
down_revision: str | Sequence[str] | None = "5161d253bf8e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    # Existing rows (none in practice: ingestion starts in Phase 1) get an empty
    # section_key so the NOT NULL column can be added; the default is then dropped
    # in a second batch so new rows must always name their section.
    with op.batch_alter_table("corpus_chunk", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("section_key", sa.String(length=64), nullable=False, server_default="")
        )
        batch_op.add_column(sa.Column("as_of", sa.Date(), nullable=True))
        batch_op.add_column(sa.Column("source_fields", sa.JSON(), nullable=True))
        batch_op.create_index(
            batch_op.f("ix_corpus_chunk_section_key"), ["section_key"], unique=False
        )
    with op.batch_alter_table("corpus_chunk", schema=None) as batch_op:
        batch_op.alter_column("section_key", server_default=None)


def downgrade() -> None:
    """Downgrade schema."""
    with op.batch_alter_table("corpus_chunk", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_corpus_chunk_section_key"))
        batch_op.drop_column("source_fields")
        batch_op.drop_column("as_of")
        batch_op.drop_column("section_key")
