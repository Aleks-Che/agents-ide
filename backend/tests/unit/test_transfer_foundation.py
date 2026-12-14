from __future__ import annotations

import json
import logging
import os
import time
import uuid
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.config import Settings
from agents_ide.domain.transcript import (
    TranscriptExcluded,
    TranscriptMessage,
    TranscriptPart,
    TranscriptRedaction,
    TranscriptV1,
    apply_redactions,
    build_context_handoff_package,
    compute_message_fingerprint,
    compute_transcript_fingerprint,
    normalize_text,
    scan_secrets,
    verify_message_sequence,
)
from agents_ide.errors import AppError
from agents_ide.logging import JsonFormatter, _known_secrets
from agents_ide.operations.storage import collect_garbage
from agents_ide.persistence.database import MIGRATIONS_DIRECTORY, create_database
from agents_ide.persistence.models import (
    Chat,
    HarnessProfile,
    HarnessProjectBinding,
    HarnessSessionIndex,
    Message,
    PipelineBinding,
    PipelineTemplate,
    PipelineVersion,
    Project,
    Run,
    TranscriptSnapshot,
    TransferItem,
    TransferJob,
    TransferPreview,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.transfer_blobs import TransferBlobStore


def _alembic_config(connection: object) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    config.attributes["connection"] = connection
    return config


def _make_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        port=18766,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    prepare_data_dir(settings.data_dir)
    return settings


def _uid() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# 1. Migration 0029 -> 0030 backward compatibility, constraints & downgrade
# ---------------------------------------------------------------------------


def test_migration_0029_to_0030_preserves_existing_data_and_roundtrips(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    engine = create_database(settings)
    try:
        # Upgrade to 0029 first and seed existing domain entities including an active Run.
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            command.upgrade(_alembic_config(conn), "0029_run_review_drafts")

        now = time.time()
        project_id = _uid()
        chat_id = _uid()
        msg_id = _uid()
        profile_id = _uid()
        tpl_id = _uid()
        ver_id = _uid()
        bind_id = _uid()
        run_id = _uid()

        with Session(engine) as session:
            session.add(
                Project(
                    id=project_id,
                    name="existing-project",
                    workspace_entered_path=str(tmp_path / "repo"),
                    workspace_normalized_path=str(tmp_path / "repo"),
                    workspace_identity_dev=101,
                    workspace_identity_ino=202,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                Chat(
                    id=chat_id,
                    project_id=project_id,
                    title="Existing Local Chat",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                Message(
                    id=msg_id,
                    chat_id=chat_id,
                    role="user",
                    content="Keep this message intact across migration",
                    created_at=now,
                )
            )
            session.add(
                HarnessProfile(
                    id=profile_id,
                    name="codex-default",
                    harness_kind="codex",
                    executable_path="codex",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                PipelineTemplate(
                    id=tpl_id,
                    name="tpl-1",
                    schema_version="1",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                PipelineVersion(
                    id=ver_id,
                    template_id=tpl_id,
                    version_number=1,
                    schema_version="1",
                    graph_json="{}",
                    execution_hash="a" * 64,
                    policy_hash="b" * 64,
                    created_at=now,
                )
            )
            session.add(
                PipelineBinding(
                    id=bind_id,
                    version_id=ver_id,
                    project_id=project_id,
                    name="binding-1",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                Run(
                    id=run_id,
                    idempotency_key="run-idem-1",
                    project_id=project_id,
                    chat_id=chat_id,
                    pipeline_version_id=ver_id,
                    binding_id=bind_id,
                    state="running",
                    schema_version="1",
                    execution_hash="a" * 64,
                    policy_hash="b" * 64,
                    snapshot_json="{}",
                    resolved_settings_json="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()

        # Upgrade to 0030_harness_transfers.
        with engine.connect() as conn:
            command.upgrade(_alembic_config(conn), "0030_harness_transfers")

        inspector = inspect(engine)
        tables = set(inspector.get_table_names())
        expected_new_tables = {
            "harness_project_bindings",
            "harness_session_index",
            "transcript_snapshots",
            "transfer_previews",
            "transfer_jobs",
            "transfer_items",
        }
        assert expected_new_tables.issubset(tables)

        # Verify all pre-existing data is intact and queryable.
        with Session(engine) as session:
            assert session.get(Project, project_id) is not None
            assert session.get(Chat, chat_id) is not None
            msg = session.get(Message, msg_id)
            assert msg is not None and msg.content == "Keep this message intact across migration"
            assert session.get(HarnessProfile, profile_id) is not None
            run = session.get(Run, run_id)
            assert run is not None and run.state == "running"

            # Populate all 6 new ORM models and verify uniqueness constraints.
            binding = HarnessProjectBinding(
                id=_uid(),
                source_kind="codex",
                harness_profile_id=profile_id,
                store_id="codex:local-store",
                external_project_id="proj-ext-1",
                name="math-portal",
                canonical_path=str(tmp_path / "repo"),
                roots_json=json.dumps([str(tmp_path / "repo")]),
                workspace_identity_dev=101,
                workspace_identity_ino=202,
                local_project_id=project_id,
                binding_status="active",
            )
            session.add(binding)

            # Duplicate titles are allowed across distinct external_session_id rows.
            s1 = HarnessSessionIndex(
                id=_uid(),
                store_id="codex:local-store",
                harness_kind="codex",
                external_session_id="thread-1",
                cwd=str(tmp_path / "repo"),
                title="Same Title",
            )
            s2 = HarnessSessionIndex(
                id=_uid(),
                store_id="codex:local-store",
                harness_kind="codex",
                external_session_id="thread-2",
                parent_external_session_id="thread-1",
                session_kind="branch",
                cwd=str(tmp_path / "repo"),
                title="Same Title",
            )
            session.add_all([s1, s2])

            snap = TranscriptSnapshot(
                id=_uid(),
                store_id="codex:local-store",
                source_kind="codex",
                external_session_id="thread-1",
                content_sha256="c" * 64,
                byte_size=1234,
                blob_ref="d" * 32,
                retention_kind="temporary",
                expires_at=now + 3600,
            )
            preview = TransferPreview(
                id=_uid(),
                checksum="e" * 64,
                request_json="{}",
                preview_json="{}",
                expires_at=now + 600,
            )
            job_id = _uid()
            job = TransferJob(
                id=job_id,
                operation="copy_chat",
                mode="full_import",
                idempotency_key="transfer-idem-1",
                request_hash="f" * 64,
                preview_id=preview.id,
                preview_checksum=preview.checksum,
                source_kind="codex",
                source_profile_id=profile_id,
                source_store_id="codex:local-store",
                target_kind="opencode",
                target_store_id="opencode:local-store",
                lease_owner="worker-1",
                lease_expires_at=now + 60,
                owner_pid=os.getpid(),
                owner_create_time=now,
                generation=1,
            )
            item = TransferItem(
                id=_uid(),
                job_id=job_id,
                ordinal=0,
                source_session_id="thread-1",
                source_title="Same Title",
                source_fingerprint="1" * 64,
                snapshot_id=snap.id,
                operation_marker="marker-" + _uid(),
                mode="full_import",
            )
            session.add_all([snap, preview, job, item])
            session.commit()

            loaded_job = session.get(TransferJob, job_id)
            assert loaded_job is not None
            assert len(loaded_job.items) == 1
            assert loaded_job.items[0].source_session_id == "thread-1"

        # Verify unique constraints are enforced on the new tables.
        with Session(engine) as session:
            session.add(
                HarnessProjectBinding(
                    id=_uid(),
                    source_kind="codex",
                    store_id="codex:local-store",
                    name="duplicate",
                    canonical_path=str(tmp_path / "repo"),
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                TransferJob(
                    id=_uid(),
                    operation="copy_chat",
                    mode="full_import",
                    idempotency_key="transfer-idem-1",
                    request_hash="f" * 64,
                    preview_id=_uid(),
                    preview_checksum="e" * 64,
                    source_kind="codex",
                    source_store_id="codex:local-store",
                    target_kind="opencode",
                    target_store_id="opencode:local-store",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # Downgrade to 0029 and verify existing 0029 data survives, then re-upgrade to 0030.
        with engine.connect() as conn:
            command.downgrade(_alembic_config(conn), "0029_run_review_drafts")

        after_down_tables = set(inspect(engine).get_table_names())
        assert expected_new_tables.isdisjoint(after_down_tables)

        with Session(engine) as session:
            assert session.get(Project, project_id) is not None
            assert session.get(Message, msg_id) is not None
            assert session.get(Run, run_id) is not None

        with engine.connect() as conn:
            command.upgrade(_alembic_config(conn), "0030_harness_transfers")

        assert expected_new_tables.issubset(set(inspect(engine).get_table_names()))
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. Protected DPAPI Blob Store, log safety & TTL garbage collection
# ---------------------------------------------------------------------------


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="DPAPI requires Windows")
def test_transfer_blob_store_dpapi_traversal_prune_and_no_content_in_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    settings = _make_settings(tmp_path)
    store = TransferBlobStore.for_data_dir(settings.data_dir)
    assert store.directory == settings.data_dir / "artifacts" / "transfers"
    # Passing data_dir directly resolves to the same compliant subdirectory.
    assert TransferBlobStore(settings.data_dir).directory == store.directory

    unique_phrase = "CONFIDENTIAL_TRANSCRIPT_BODY_Привет_🚀_987654321"
    payload = {"title": "Secret Chat", "body": unique_phrase, "count": 42}
    known_before = set(_known_secrets)

    with caplog.at_level(logging.DEBUG):
        blob_ref, sha256, byte_size = store.put_json(payload)
        assert store.exists(blob_ref)
        assert len(sha256) == 64
        assert byte_size > len(unique_phrase.encode("utf-8"))

        # Verify data_dir top-level whitelist remains valid.
        prepare_data_dir(settings.data_dir)

        # Ciphertext on disk must not contain plaintext.
        disk_path = store.directory / f"{blob_ref}.dpapi"
        raw_ciphertext = disk_path.read_bytes()
        assert unique_phrase.encode("utf-8") not in raw_ciphertext

        # Round-trip decrypt matches exactly.
        assert store.get_json(blob_ref) == payload

        # Raw bytes round-trip.
        raw_ref, raw_sha, raw_len = store.put_bytes(unique_phrase.encode("utf-8"))
        assert store.get_bytes(raw_ref) == unique_phrase.encode("utf-8")
        assert raw_len == len(unique_phrase.encode("utf-8"))
        assert len(raw_sha) == 64

        # Delete works and is idempotent.
        assert store.delete(raw_ref) is True
        assert store.delete(raw_ref) is False
        assert store.exists(raw_ref) is False

    # Transcript body must NEVER be registered in global _known_secrets or logged.
    assert _known_secrets == known_before
    formatter = JsonFormatter()
    formatted_logs = "\n".join(formatter.format(rec) for rec in caplog.records)
    assert unique_phrase not in formatted_logs

    # Path traversal and malformed blob_ref rejection.
    for bad_ref in (
        "../secrets/deadbeef",
        "..\\evil",
        "deadbeef",
        "A" * 32,
        "0" * 31,
        "0" * 33,
        "0" * 31 + "/",
        "",
    ):
        with pytest.raises(AppError) as exc:
            store.get_bytes(bad_ref)
        assert exc.value.code == "transfer_blob_invalid"
        with pytest.raises(AppError) as exc_del:
            store.delete(bad_ref)
        assert exc_del.value.code == "transfer_blob_invalid"
        with pytest.raises(AppError) as exc_ex:
            store.exists(bad_ref)
        assert exc_ex.value.code == "transfer_blob_invalid"

    # Corrupt ciphertext must raise transfer_blob_unavailable and preserve ciphertext file.
    corrupt_ref, _, _ = store.put_bytes(b"original-data")
    corrupt_path = store.directory / f"{corrupt_ref}.dpapi"
    corrupt_path.write_bytes(b"corrupted-ciphertext")
    with pytest.raises(AppError) as exc_corrupt:
        store.get_bytes(corrupt_ref)
    assert exc_corrupt.value.code == "transfer_blob_unavailable"
    assert corrupt_path.read_bytes() == b"corrupted-ciphertext"

    # Prune unreferenced removes old unreferenced blobs while keeping active and fresh ones.
    old_orphan_ref, _, _ = store.put_bytes(b"old-orphan")
    old_path = store.directory / f"{old_orphan_ref}.dpapi"
    past_mtime = time.time() - 7200
    os.utime(old_path, (past_mtime, past_mtime))

    fresh_orphan_ref, _, _ = store.put_bytes(b"fresh-orphan")
    removed = store.prune_unreferenced(active_refs={blob_ref, corrupt_ref}, older_than_seconds=3600)
    assert removed == 1
    assert not store.exists(old_orphan_ref)
    assert store.exists(blob_ref)
    assert store.exists(fresh_orphan_ref)


@pytest.mark.windows
@pytest.mark.skipif(os.name != "nt", reason="DPAPI requires Windows")
def test_collect_garbage_expires_transfer_snapshots_and_unconsumed_previews(tmp_path: Path) -> None:
    settings = _make_settings(tmp_path)
    engine = create_database(settings)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            command.upgrade(_alembic_config(conn), "head")

        factory = sessionmaker(engine, expire_on_commit=False)
        blob_store = TransferBlobStore.for_data_dir(settings.data_dir)
        now = 1_750_000_000.0

        exp_ref, exp_sha, exp_size = blob_store.put_json({"kind": "expired-temp"})
        live_ref, live_sha, live_size = blob_store.put_json({"kind": "active-temp"})
        saved_ref, saved_sha, saved_size = blob_store.put_json({"kind": "saved-history"})

        exp_snap_id = _uid()
        live_snap_id = _uid()
        saved_snap_id = _uid()
        exp_unconsumed_preview_id = _uid()
        exp_consumed_preview_id = _uid()
        live_preview_id = _uid()

        with factory() as session:
            session.add_all(
                [
                    TranscriptSnapshot(
                        id=exp_snap_id,
                        store_id="codex:s1",
                        source_kind="codex",
                        external_session_id="t-exp",
                        content_sha256=exp_sha,
                        byte_size=exp_size,
                        blob_ref=exp_ref,
                        retention_kind="temporary",
                        expires_at=now - 10,
                    ),
                    TranscriptSnapshot(
                        id=live_snap_id,
                        store_id="codex:s1",
                        source_kind="codex",
                        external_session_id="t-live",
                        content_sha256=live_sha,
                        byte_size=live_size,
                        blob_ref=live_ref,
                        retention_kind="temporary",
                        expires_at=now + 3600,
                    ),
                    TranscriptSnapshot(
                        id=saved_snap_id,
                        store_id="codex:s1",
                        source_kind="codex",
                        external_session_id="t-saved",
                        content_sha256=saved_sha,
                        byte_size=saved_size,
                        blob_ref=saved_ref,
                        retention_kind="saved_history",
                        expires_at=None,
                    ),
                    TransferPreview(
                        id=exp_unconsumed_preview_id,
                        checksum="1" * 64,
                        request_json="{}",
                        preview_json="{}",
                        expires_at=now - 5,
                        consumed_by_job_id=None,
                    ),
                    TransferPreview(
                        id=exp_consumed_preview_id,
                        checksum="2" * 64,
                        request_json="{}",
                        preview_json="{}",
                        expires_at=now - 5,
                        consumed_by_job_id=_uid(),
                    ),
                    TransferPreview(
                        id=live_preview_id,
                        checksum="3" * 64,
                        request_json="{}",
                        preview_json="{}",
                        expires_at=now + 600,
                        consumed_by_job_id=None,
                    ),
                ]
            )
            session.commit()

        gc_result = collect_garbage(factory, now=now)
        assert set(gc_result.keys()) == {"events_removed", "artifact_bytes_purged"}
        assert gc_result["events_removed"] == 0
        assert gc_result["artifact_bytes_purged"] == exp_size

        # Expired blob deleted; live and saved_history blobs preserved.
        assert not blob_store.exists(exp_ref)
        assert blob_store.exists(live_ref)
        assert blob_store.exists(saved_ref)

        with factory() as session:
            exp_snap = session.get(TranscriptSnapshot, exp_snap_id)
            assert exp_snap is not None and exp_snap.deleted_at == now
            live_snap = session.get(TranscriptSnapshot, live_snap_id)
            assert live_snap is not None and live_snap.deleted_at is None
            saved_snap = session.get(TranscriptSnapshot, saved_snap_id)
            assert saved_snap is not None and saved_snap.deleted_at is None

            assert session.get(TransferPreview, exp_unconsumed_preview_id) is None
            assert session.get(TransferPreview, exp_consumed_preview_id) is not None
            assert session.get(TransferPreview, live_preview_id) is not None

        # Second pass is a clean no-op.
        assert collect_garbage(factory, now=now) == {
            "events_removed": 0,
            "artifact_bytes_purged": 0,
        }
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 3. TranscriptV1 domain engine: large history, Unicode, CRLF, secrets,
#    redaction, context handoff, and verification
# ---------------------------------------------------------------------------


def _sample_transcript(
    *,
    messages: list[TranscriptMessage],
    title: str = "Migration & Unicode Chat 🚀",
    external_session_id: str = "sess-1",
    excluded: list[TranscriptExcluded] | None = None,
) -> TranscriptV1:
    t = TranscriptV1(
        source_kind="codex",
        store_id="codex:default",
        source_profile_id="prof-1",
        external_project_id="proj-1",
        external_session_id=external_session_id,
        cwd="C:/work/project",
        title=title,
        messages=messages,
        excluded=excluded or [],
    )
    return t.model_copy(update={"fingerprint_sha256": compute_transcript_fingerprint(t)})


def test_transcript_large_unicode_crlf_and_duplicate_titles() -> None:
    messages: list[TranscriptMessage] = []
    for i in range(220):
        role = "user" if i % 2 == 0 else "assistant"
        parts = [
            TranscriptPart(
                type="text",
                text=f"Turn {i}: Привет мир! 你好世界 こんにちは 🚀\r\nLine 2 of turn {i}.",
            )
        ]
        if i % 25 == 0:
            parts.append(
                TranscriptPart(
                    type="code",
                    language="Python",
                    text=f"def fn_{i}():\r\n    return {i}\r\n",
                )
            )
        messages.append(
            TranscriptMessage(ordinal=i, external_id=f"ext-{i}", role=role, parts=parts)
        )

    t1 = _sample_transcript(messages=messages, title="Duplicate Title", external_session_id="s-1")
    t2 = _sample_transcript(messages=messages, title="Duplicate Title", external_session_id="s-2")
    assert len(t1.messages) == 220
    assert t1.fingerprint_sha256 != t2.fingerprint_sha256

    # Fingerprint changes with child sessions, filters, and target bindings.
    fp_base = compute_transcript_fingerprint(t1)
    fp_child = compute_transcript_fingerprint(t1, child_session_ids=["branch-1"])
    fp_filter = compute_transcript_fingerprint(t1, filter_options={"include_tools": True})
    fp_target = compute_transcript_fingerprint(t1, target_binding={"store_id": "opencode:1"})
    assert len({fp_base, fp_child, fp_filter, fp_target}) == 4

    # CRLF vs LF normalization produces identical message fingerprints and verifies cleanly.
    lf_messages = [
        TranscriptMessage(
            ordinal=m.ordinal,
            external_id=f"target-{m.ordinal}",
            role=m.role,
            created_at=999999.0,
            parts=[
                p.model_copy(
                    update={
                        "text": normalize_text(p.text) if p.text is not None else None,
                        "language": p.language.lower() if p.language else None,
                    }
                )
                for p in m.parts
            ],
        )
        for m in messages
    ]
    assert compute_message_fingerprint(messages[0]) == compute_message_fingerprint(lf_messages[0])
    ok, mismatches = verify_message_sequence(messages, lf_messages)
    assert ok is True
    assert mismatches == []


def test_empty_chat_and_attachments_and_tool_exclusions() -> None:
    empty = _sample_transcript(messages=[], title="Empty Chat")
    assert empty.fingerprint_sha256
    assert scan_secrets(empty) == []
    text, losses, truncated = build_context_handoff_package(empty, max_chars=2000)
    assert truncated is False
    assert "## Task" in text and "## Key Excerpts" in text and "## Open Points" in text
    assert losses == []
    assert verify_message_sequence([], []) == (True, [])

    with_media = _sample_transcript(
        messages=[
            TranscriptMessage(
                ordinal=0,
                role="user",
                parts=[
                    TranscriptPart(type="text", text="Please inspect this screenshot and diff."),
                    TranscriptPart(
                        type="attachment",
                        filename="diagram.png",
                        mime_type="image/png",
                        byte_size=4096,
                        available=True,
                    ),
                    TranscriptPart(
                        type="attachment",
                        filename="missing.pdf",
                        mime_type="application/pdf",
                        byte_size=102400,
                        available=False,
                    ),
                ],
            ),
            TranscriptMessage(
                ordinal=1,
                role="assistant",
                parts=[
                    TranscriptPart(
                        type="tool_excerpt",
                        tool_name="shell",
                        text="pytest output: 12 passed",
                    ),
                    TranscriptPart(type="text", text="Everything looks good. Ready to ship?"),
                ],
            ),
        ],
        excluded=[TranscriptExcluded(kind="mcp_config", count=2, description="MCP settings")],
    )

    handoff_default, losses_default, truncated_default = build_context_handoff_package(
        with_media, max_chars=4000
    )
    assert truncated_default is False
    assert "diagram.png" in handoff_default
    assert "missing.pdf" in handoff_default
    assert "pytest output" not in handoff_default
    loss_codes = {loss.code for loss in losses_default}
    assert "tool_excerpts_omitted" in loss_codes
    assert "unavailable_attachments" in loss_codes

    handoff_with_tools, losses_with_tools, _ = build_context_handoff_package(
        with_media,
        max_chars=4000,
        include_tool_excerpts=True,
        include_attachments_meta=False,
        provenance_note="Full history saved in Agents IDE snapshot #snap-1",
    )
    assert "pytest output: 12 passed" in handoff_with_tools
    assert "diagram.png" not in handoff_with_tools
    assert "snapshot #snap-1" in handoff_with_tools
    assert "attachments_omitted" in {loss.code for loss in losses_with_tools}


def test_secret_scanning_and_redaction_recalculates_fingerprint() -> None:
    openai_key = "sk-proj-abcdefghijklmnopqrstuvwxyz123456"
    gh_pat = "ghp_1234567890abcdefghijklmnopqrstuv"
    gh_fine = "github_pat_11ABCDEFG0123456789_abcdefghijklm"
    aws_key = "AKIAIOSFODNN7EXAMPLE"
    bearer = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    pem_key = (
        "-----BEGIN RSA PRIVATE KEY-----\n"
        "MIIEowIBAAKCAQEA1234567890abcdef\n"
        "-----END RSA PRIVATE KEY-----"
    )
    pw_val = "SuperSecretPass99!"

    transcript = _sample_transcript(
        messages=[
            TranscriptMessage(
                ordinal=0,
                role="user",
                parts=[
                    TranscriptPart(
                        type="text",
                        text=(
                            f"OpenAI: {openai_key}\n"
                            f"GitHub1: {gh_pat}\n"
                            f"GitHub2: {gh_fine}\n"
                            f"AWS: {aws_key}\n"
                            f"Header: Authorization: Bearer {bearer}\n"
                            f"password={pw_val}\n"
                        ),
                    ),
                    TranscriptPart(type="code", language="pem", text=pem_key),
                ],
            ),
            TranscriptMessage(
                ordinal=1,
                role="assistant",
                parts=[TranscriptPart(type="text", text="Do not paste secrets into chat.")],
            ),
        ]
    )

    findings = scan_secrets(transcript)
    kinds = {f.kind for f in findings}
    assert {
        "openai_api_key",
        "github_token",
        "aws_access_key",
        "bearer_token",
        "secret_assignment",
        "pem_private_key",
    }.issubset(kinds)

    # Masked previews must NEVER expose raw secrets.
    all_raw = (openai_key, gh_pat, gh_fine, aws_key, bearer, pw_val, "MIIEowIBAAKCAQEA")
    for finding in findings:
        for secret in all_raw:
            assert secret not in finding.masked_preview

    # Redact all detected secrets by finding_id + one full-part manual redaction.
    redacted = apply_redactions(
        transcript,
        redactions=[
            TranscriptRedaction(
                message_ordinal=1,
                part_index=0,
                replacement_text="[Manually edited assistant note]",
            )
        ],
        redact_finding_ids=[f.finding_id for f in findings],
    )

    # Original transcript is not mutated.
    assert openai_key in (transcript.messages[0].parts[0].text or "")
    # Redacted transcript removes all raw secrets and updates fingerprint + losses.
    redacted_text_0 = redacted.messages[0].parts[0].text or ""
    redacted_code_0 = redacted.messages[0].parts[1].text or ""
    for secret in all_raw:
        assert secret not in redacted_text_0
        assert secret not in redacted_code_0
    assert redacted.messages[1].parts[0].text == "[Manually edited assistant note]"
    assert redacted.fingerprint_sha256 != transcript.fingerprint_sha256
    assert redacted.fingerprint_sha256 == compute_transcript_fingerprint(redacted)
    assert any(
        loss.code == "content_redacted" and loss.severity == "info" for loss in redacted.losses
    )
    # Re-scanning the redacted transcript yields zero findings.
    assert scan_secrets(redacted) == []


def test_context_handoff_truncation_is_deterministic_and_reports_losses() -> None:
    messages: list[TranscriptMessage] = []
    for i in range(60):
        role = "user" if i % 2 == 0 else "assistant"
        parts = [
            TranscriptPart(
                type="text",
                text=(
                    f"Message {i}: Detailed engineering discussion about transfer architecture "
                    + ("x" * 300)
                    + ("\nShould we confirm archive separately?" if i == 59 else "")
                ),
            )
        ]
        if i in (5, 25, 55):
            parts.append(
                TranscriptPart(
                    type="code",
                    language="python",
                    text=f"def step_{i}():\n    return 'ok-{i}'\n",
                )
            )
        messages.append(TranscriptMessage(ordinal=i, role=role, parts=parts))

    transcript = _sample_transcript(messages=messages, title="Long Session")
    pkg1, losses1, trunc1 = build_context_handoff_package(
        transcript,
        max_chars=3000,
        provenance_note="Saved in IDE",
    )
    pkg2, losses2, trunc2 = build_context_handoff_package(
        transcript,
        max_chars=3000,
        provenance_note="Saved in IDE",
    )

    assert trunc1 is True and trunc2 is True
    assert pkg1 == pkg2
    assert losses1 == losses2
    assert len(pkg1) <= 3000
    assert "Full saved history: 60 message(s)" in pkg1
    assert "First-turn context budget: 3000 char(s)" in pkg1
    assert "## Task" in pkg1
    assert "## Key Excerpts" in pkg1
    assert "## Open Points" in pkg1
    assert "Should we confirm archive separately?" in pkg1
    assert any(loss.code == "context_truncated" and loss.severity == "warning" for loss in losses1)


def test_verify_message_sequence_reports_exact_mismatches() -> None:
    expected = [
        TranscriptMessage(
            ordinal=0,
            role="user",
            parts=[
                TranscriptPart(type="text", text="Hello\r\nWorld"),
                TranscriptPart(
                    type="attachment",
                    filename="spec.md",
                    mime_type="text/markdown",
                    byte_size=128,
                    available=True,
                ),
            ],
        ),
        TranscriptMessage(
            ordinal=1,
            role="assistant",
            parts=[TranscriptPart(type="code", language="python", text="print(1)\n")],
        ),
    ]

    actual_bad = [
        TranscriptMessage(
            ordinal=0,
            role="assistant",  # role mismatch
            parts=[
                TranscriptPart(type="text", text="Hello\nDifferent"),  # text mismatch
                TranscriptPart(
                    type="attachment",
                    filename="spec.md",
                    mime_type="text/markdown",
                    byte_size=999,  # attachment size mismatch
                    available=True,
                ),
            ],
        ),
        TranscriptMessage(
            ordinal=1,
            role="assistant",
            parts=[
                TranscriptPart(type="code", language="javascript", text="print(1)\n"),  # lang
            ],
        ),
        TranscriptMessage(
            ordinal=2,
            role="user",
            parts=[TranscriptPart(type="text", text="Extra message")],
        ),
    ]

    ok, mismatches = verify_message_sequence(expected, actual_bad)
    assert ok is False
    joined = "\n".join(mismatches)
    assert "message_count_mismatch" in joined
    assert "message[0].role_mismatch" in joined
    assert "message[0].part[0].text_mismatch" in joined
    assert "message[0].part[1].attachment_mismatch" in joined
    assert "message[1].part[0].language_mismatch" in joined
