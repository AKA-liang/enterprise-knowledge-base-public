"""Version-bound derived embeddings; originals and parsed manifests are unchanged."""

import sqlalchemy as sa
from alembic import op

revision = "20261023_g001"
down_revision = "20261020_e002"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "chunk_embeddings",
        sa.Column("chunk_id", sa.Uuid(as_uuid=False), nullable=False),
        sa.Column("profile", sa.String(100), nullable=False),
        sa.Column("source_sha256", sa.String(64), nullable=False),
        sa.Column("vector_b64", sa.Text(), nullable=False),
        sa.Column("signature", sa.String(64), nullable=False),
        sa.ForeignKeyConstraint(["chunk_id"], ["parsed_chunks.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("chunk_id"),
    )


def downgrade():
    op.drop_table("chunk_embeddings")
