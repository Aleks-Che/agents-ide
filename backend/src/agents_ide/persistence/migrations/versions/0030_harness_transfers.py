"""Harness project bindings, session index, transcript snapshots, and transfer jobs."""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0030_harness_transfers"
down_revision = "0029_run_review_drafts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "harness_project_bindings",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("source_kind", sa.String(32), nullable=False),
        sa.Column(
            "harness_profile_id",
            sa.String(32),
            sa.ForeignKey("harness_profiles.id"),
            nullable=True,
        ),
        sa.Column("store_id", sa.String(128), nullable=False),
        sa.Column("external_project_id", sa.String(256), nullable=True),
        sa.Column("name", sa.String(256), nullable=False),
        sa.Column("canonical_path", sa.String(1024), nullable=False),
        sa.Column("roots_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("workspace_identity_dev", sa.BigInteger(), nullable=True),
        sa.Column("workspace_identity_ino", sa.BigInteger(), nullable=True),
        sa.Column("local_project_id", sa.String(32), sa.ForeignKey("projects.id"), nullable=True),
        sa.Column("binding_status", sa.String(32), nullable=False, server_default="active"),
        sa.Column("hidden_at", sa.Float(), nullable=True),
        sa.Column("hidden_by_transfer_id", sa.String(32), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
        sa.UniqueConstraint(
            "store_id", "canonical_path", name="uq_harness_project_bindings_store_path"
        ),
        sa.CheckConstraint(
            "source_kind IN ('ide','codex','opencode')",
            name="ck_harness_project_bindings_source_kind",
        ),
        sa.CheckConstraint(
            "binding_status IN ('active','ide_only_until_first_message','hidden')",
            name="ck_harness_project_bindings_status",
        ),
    )
    op.create_index(
        "ix_harness_project_bindings_local_project",
        "harness_project_bindings",
        ["local_project_id"],
    )
    op.create_index(
        "ix_harness_project_bindings_profile",
        "harness_project_bindings",
        ["harness_profile_id"],
    )

    op.create_table(
        "harness_session_index",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("store_id", sa.String(128), nullable=False),
        sa.Column("harness_kind", sa.String(32), nullable=False),
        sa.Column("external_session_id", sa.String(256), nullable=False),
        sa.Column("external_project_id", sa.String(256), nullable=True),
        sa.Column("parent_external_session_id", sa.String(256), nullable=True),
        sa.Column("session_kind", sa.String(32), nullable=False, server_default="main"),
        sa.Column("cwd", sa.String(1024), nullable=True),
        sa.Column("title", sa.String(512), nullable=False),
        sa.Column("archived", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("message_count", sa.Integer(), nullable=True),
        sa.Column("source_updated_at", sa.Float(), nullable=True),
        sa.Column("provenance_json", sa.Text(), nullable=True),
        sa.Column("metadata_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("last_synced_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
        sa.UniqueConstraint(
            "store_id", "external_session_id", name="uq_harness_session_index_store_session"
        ),
        sa.CheckConstraint(
            "harness_kind IN ('ide','codex','opencode')",
            name="ck_harness_session_index_kind",
        ),
        sa.CheckConstraint(
            "session_kind IN ('main','branch','service')",
            name="ck_harness_session_index_session_kind",
        ),
    )
    op.create_index(
        "ix_harness_session_index_store_cwd",
        "harness_session_index",
        ["store_id", "cwd"],
    )
    op.create_index(
        "ix_harness_session_index_store_parent",
        "harness_session_index",
        ["store_id", "parent_external_session_id"],
    )

    op.create_table(
        "transcript_snapshots",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("store_id", sa.String(128), nullable=False),
        sa.Column("source_kind", sa.String(32), nullable=False),
        sa.Column("external_session_id", sa.String(256), nullable=False),
        sa.Column("schema_version", sa.String(32), nullable=False, server_default="TranscriptV1"),
        sa.Column("content_sha256", sa.String(64), nullable=False),
        sa.Column("byte_size", sa.Integer(), nullable=False),
        sa.Column("blob_ref", sa.String(64), nullable=False),
        sa.Column("retention_kind", sa.String(32), nullable=False, server_default="temporary"),
        sa.Column("expires_at", sa.Float(), nullable=True),
        sa.Column("deleted_at", sa.Float(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
        sa.CheckConstraint(
            "retention_kind IN ('temporary','saved_history')",
            name="ck_transcript_snapshots_retention",
        ),
    )
    op.create_index(
        "ix_transcript_snapshots_retention_expires",
        "transcript_snapshots",
        ["retention_kind", "expires_at"],
    )

    op.create_table(
        "transfer_previews",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("request_json", sa.Text(), nullable=False),
        sa.Column("preview_json", sa.Text(), nullable=False),
        sa.Column("redactions_json", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.Float(), nullable=False),
        sa.Column("consumed_by_job_id", sa.String(32), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
    )
    op.create_index("ix_transfer_previews_expires", "transfer_previews", ["expires_at"])

    op.create_table(
        "transfer_jobs",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("operation", sa.String(32), nullable=False),
        sa.Column("mode", sa.String(32), nullable=False),
        sa.Column("format_version", sa.String(32), nullable=False, server_default="TranscriptV1"),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("preview_id", sa.String(32), nullable=False),
        sa.Column("preview_checksum", sa.String(64), nullable=False),
        sa.Column("source_kind", sa.String(32), nullable=False),
        sa.Column("source_profile_id", sa.String(32), nullable=True),
        sa.Column("source_store_id", sa.String(128), nullable=False),
        sa.Column("target_kind", sa.String(32), nullable=False),
        sa.Column("target_profile_id", sa.String(32), nullable=True),
        sa.Column("target_store_id", sa.String(128), nullable=False),
        sa.Column("source_workspace_path", sa.String(1024), nullable=True),
        sa.Column("target_workspace_path", sa.String(1024), nullable=True),
        sa.Column("target_project_id", sa.String(256), nullable=True),
        sa.Column(
            "target_project_created", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("target_binding_id", sa.String(32), nullable=True),
        sa.Column("source_binding_id", sa.String(32), nullable=True),
        sa.Column(
            "source_binding_hidden", sa.Boolean(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("options_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("state", sa.String(32), nullable=False, server_default="queued"),
        sa.Column("state_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("lease_owner", sa.String(64), nullable=True),
        sa.Column("lease_expires_at", sa.Float(), nullable=True),
        sa.Column("owner_pid", sa.Integer(), nullable=True),
        sa.Column("owner_create_time", sa.Float(), nullable=True),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cancel_requested", sa.Boolean(), nullable=False, server_default=sa.text("0")),
        sa.Column("archive_confirmed_at", sa.Float(), nullable=True),
        sa.Column("summary_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("finished_at", sa.Float(), nullable=True),
        sa.UniqueConstraint("idempotency_key", name="uq_transfer_jobs_idempotency"),
        sa.CheckConstraint(
            "operation IN ('copy_chat','copy_chats','copy_project',"
            "'move_chat','move_chats','move_project','continue_in')",
            name="ck_transfer_jobs_operation",
        ),
        sa.CheckConstraint(
            "mode IN ('full_import','context_handoff','first_message_draft')",
            name="ck_transfer_jobs_mode",
        ),
    )
    op.create_index(
        "ix_transfer_jobs_state_lease",
        "transfer_jobs",
        ["state", "lease_expires_at"],
    )
    op.create_index(
        "ix_transfer_jobs_target_store",
        "transfer_jobs",
        ["target_store_id"],
    )

    op.create_table(
        "transfer_items",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("transfer_jobs.id"), nullable=False),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("source_session_id", sa.String(256), nullable=False),
        sa.Column("source_title", sa.String(512), nullable=False),
        sa.Column("source_cwd", sa.String(1024), nullable=True),
        sa.Column("target_cwd", sa.String(1024), nullable=True),
        sa.Column("source_fingerprint", sa.String(64), nullable=False),
        sa.Column("source_version", sa.Integer(), nullable=True),
        sa.Column("child_session_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("snapshot_id", sa.String(32), nullable=True),
        sa.Column("operation_marker", sa.String(64), nullable=False),
        sa.Column("mode", sa.String(32), nullable=False),
        sa.Column("conflict_resolution", sa.String(32), nullable=False, server_default="suffix"),
        sa.Column("target_title", sa.String(512), nullable=True),
        sa.Column("target_session_id", sa.String(256), nullable=True),
        sa.Column("draft_text_blob_ref", sa.String(64), nullable=True),
        sa.Column("intent_recorded_at", sa.Float(), nullable=True),
        sa.Column("state", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("verification_state", sa.String(32), nullable=False, server_default="pending"),
        sa.Column("verification_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("archive_state", sa.String(32), nullable=False, server_default="none"),
        sa.Column("archive_block_reason", sa.Text(), nullable=True),
        sa.Column("archived_children_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("losses_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.Float(), nullable=False, server_default="0"),
        sa.Column("updated_at", sa.Float(), nullable=False, server_default="0"),
        sa.UniqueConstraint("job_id", "source_session_id", name="uq_transfer_items_job_source"),
        sa.UniqueConstraint("operation_marker", name="uq_transfer_items_operation_marker"),
    )
    op.create_index("ix_transfer_items_job", "transfer_items", ["job_id"])


def downgrade() -> None:
    op.drop_table("transfer_items")
    op.drop_table("transfer_jobs")
    op.drop_table("transfer_previews")
    op.drop_table("transcript_snapshots")
    op.drop_table("harness_session_index")
    op.drop_table("harness_project_bindings")
