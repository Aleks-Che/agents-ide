"""Persist revisioned, per-run diff review drafts."""

import sqlalchemy as sa
from alembic import op

revision = "0029_run_review_drafts"
down_revision = "0028_harness_capabilities"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_review_drafts",
        sa.Column(
            "run_id", sa.String(32), sa.ForeignKey("runs.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("notes_json", sa.Text(), nullable=False),
        sa.Column("submitted_command", sa.String(64)),
    )


def downgrade() -> None:
    op.drop_table("run_review_drafts")
