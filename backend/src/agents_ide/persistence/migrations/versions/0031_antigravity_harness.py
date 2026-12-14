"""Widen harness CHECK constraints to include antigravity."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0031_antigravity_harness"
down_revision = "0030_harness_transfers"
branch_labels = None
depends_on = None


def _harness_profiles_table(harness_kind_expr: str) -> sa.Table:
    metadata = sa.MetaData()
    return sa.Table(
        "harness_profiles",
        metadata,
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("harness_kind", sa.String(32), nullable=False),
        sa.Column("executable_path", sa.String(512), nullable=True),
        sa.Column("settings_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("archived_at", sa.Float(), nullable=True),
        sa.Column("version", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("created_at", sa.Float(), nullable=False),
        sa.Column("updated_at", sa.Float(), nullable=False),
        sa.Column("catalog_models_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("catalog_fetched_at", sa.Float(), nullable=True),
        sa.Column("catalog_ttl_seconds", sa.Integer(), nullable=False, server_default="900"),
        sa.Column("last_test_status", sa.String(16), nullable=True),
        sa.Column("last_test_at", sa.Float(), nullable=True),
        sa.Column("catalog_fingerprint", sa.String(64), nullable=True),
        sa.Column("catalog_metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("capability_report_json", sa.Text(), nullable=True),
        sa.CheckConstraint(harness_kind_expr, name="ck_harness_kind"),
        sa.UniqueConstraint("name", name="uq_harness_name"),
        sa.Index("ix_harness_archived", "archived_at"),
    )


def _replace_harness_constraints(
    *,
    profile_kind_expr: str,
    binding_source_kind_expr: str,
    session_index_kind_expr: str,
) -> None:
    bind = op.get_bind()
    driver = bind.connection.driver_connection
    assert driver is not None
    if not driver.in_transaction:
        bind.exec_driver_sql("BEGIN IMMEDIATE")

    with bind.begin_nested():
        # harness_profiles is referenced by model_group_members (ON DELETE RESTRICT)
        # and harness_project_bindings. Stage child rows in temp tables inside this
        # transaction so PRAGMA foreign_keys=ON remains enforced throughout.
        op.execute(
            "CREATE TEMP TABLE ag_0031_model_group_members AS "
            "SELECT * FROM model_group_members WHERE harness_profile_id IS NOT NULL"
        )
        op.execute("DELETE FROM model_group_members WHERE harness_profile_id IS NOT NULL")
        op.execute(
            "CREATE TEMP TABLE ag_0031_project_bindings AS SELECT * FROM harness_project_bindings"
        )
        op.execute("DELETE FROM harness_project_bindings")

        # 0002_domain created an unnamed CHECK constraint on harness_profiles;
        # recreating via copy_from replaces it cleanly with named ck_harness_kind.
        with op.batch_alter_table(
            "harness_profiles",
            copy_from=_harness_profiles_table(profile_kind_expr),
            recreate="always",
        ):
            pass

        with op.batch_alter_table("harness_project_bindings", recreate="always") as batch:
            batch.drop_constraint("ck_harness_project_bindings_source_kind", type_="check")
            batch.create_check_constraint(
                "ck_harness_project_bindings_source_kind",
                binding_source_kind_expr,
            )

        op.execute("INSERT INTO harness_project_bindings SELECT * FROM ag_0031_project_bindings")
        op.execute("DROP TABLE ag_0031_project_bindings")

        op.execute("INSERT INTO model_group_members SELECT * FROM ag_0031_model_group_members")
        op.execute("DROP TABLE ag_0031_model_group_members")

        with op.batch_alter_table("harness_session_index", recreate="always") as batch:
            batch.drop_constraint("ck_harness_session_index_kind", type_="check")
            batch.create_check_constraint(
                "ck_harness_session_index_kind",
                session_index_kind_expr,
            )

        if bind.exec_driver_sql("PRAGMA foreign_key_check").first() is not None:
            raise RuntimeError("Antigravity migration violated foreign keys")


def upgrade() -> None:
    _replace_harness_constraints(
        profile_kind_expr="harness_kind IN ('codex','opencode','antigravity')",
        binding_source_kind_expr="source_kind IN ('ide','codex','opencode','antigravity')",
        session_index_kind_expr="harness_kind IN ('ide','codex','opencode','antigravity')",
    )


def downgrade() -> None:
    bind = op.get_bind()
    checks = (
        ("harness_profiles", "harness_kind"),
        ("harness_project_bindings", "source_kind"),
        ("harness_session_index", "harness_kind"),
    )
    for table, column in checks:
        if (
            bind.exec_driver_sql(
                f"SELECT 1 FROM {table} WHERE {column} = 'antigravity' LIMIT 1"
            ).first()
            is not None
        ):
            raise RuntimeError(f"Cannot downgrade: {table} still contains 'antigravity' rows")

    _replace_harness_constraints(
        profile_kind_expr="harness_kind IN ('codex','opencode')",
        binding_source_kind_expr="source_kind IN ('ide','codex','opencode')",
        session_index_kind_expr="harness_kind IN ('ide','codex','opencode')",
    )
