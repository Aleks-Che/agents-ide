"""Remember observations for the installed harness executable."""

import sqlalchemy as sa
from alembic import op

revision = "0028_harness_capabilities"
down_revision = "0027_process_attempt_index"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("harness_profiles", sa.Column("capability_report_json", sa.Text()))


def downgrade() -> None:
    op.drop_column("harness_profiles", "capability_report_json")
