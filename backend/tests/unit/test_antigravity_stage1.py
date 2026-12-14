from __future__ import annotations

import json
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from pydantic import ValidationError
from sqlalchemy import inspect
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from agents_ide.adapters.model_catalog import parameters_for
from agents_ide.config import Settings
from agents_ide.domain.graph_schema import node_schemas
from agents_ide.domain.schemas import (
    HarnessCapabilityReport,
    HarnessProfileCreate,
)
from agents_ide.domain.schemas import (
    HarnessProfile as HarnessProfileSchema,
)
from agents_ide.domain.transcript import TranscriptV1
from agents_ide.errors import AppError
from agents_ide.persistence.database import MIGRATIONS_DIRECTORY, create_database
from agents_ide.persistence.models import (
    Chat,
    HarnessProfile,
    HarnessProjectBinding,
    HarnessSessionIndex,
    Message,
    ModelGroup,
    ModelGroupMember,
    PipelineBinding,
    PipelineTemplate,
    PipelineVersion,
    Project,
    Run,
    TransferItem,
    TransferJob,
    TransferPreview,
)
from agents_ide.security import native_credentials
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.services import harness_discovery


def _alembic_config(connection: object) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    config.attributes["connection"] = connection
    return config


def _make_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        port=18771,
        frontend_dir=tmp_path / "frontend",
        dev_origin="http://127.0.0.1:5173",
    )
    prepare_data_dir(settings.data_dir)
    return settings


def _uid() -> str:
    return uuid.uuid4().hex


# ---------------------------------------------------------------------------
# 1. Migration 0030 -> 0031 on a populated SQLite database
# ---------------------------------------------------------------------------


def test_migration_0030_to_0031_preserves_populated_db_and_widens_constraints(
    tmp_path: Path,
) -> None:
    settings = _make_settings(tmp_path)
    engine = create_database(settings)
    try:
        with engine.connect() as conn:
            conn.exec_driver_sql("PRAGMA journal_mode=WAL")
            conn.commit()
            command.upgrade(_alembic_config(conn), "0030_harness_transfers")

        now = time.time()
        project_id = _uid()
        chat_id = _uid()
        msg_id = _uid()
        codex_profile_id = _uid()
        opencode_profile_id = _uid()
        group_id = _uid()
        member_id = _uid()
        tpl_id = _uid()
        ver_id = _uid()
        bind_id = _uid()
        run_id = _uid()
        proj_binding_id = _uid()
        session_idx_id = _uid()
        preview_id = _uid()
        transfer_job_id = _uid()
        transfer_item_id = _uid()

        with Session(engine) as session:
            session.add(
                Project(
                    id=project_id,
                    name="existing-project",
                    workspace_entered_path=str(tmp_path / "repo"),
                    workspace_normalized_path=str(tmp_path / "repo"),
                    workspace_identity_dev=11,
                    workspace_identity_ino=22,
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
                    content="Preserve across 0031 migration",
                    created_at=now,
                )
            )
            session.add(
                HarnessProfile(
                    id=codex_profile_id,
                    name="Codex",
                    harness_kind="codex",
                    executable_path="codex",
                    settings_json='{"permission_mode":"read_only"}',
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                HarnessProfile(
                    id=opencode_profile_id,
                    name="OpenCode",
                    harness_kind="opencode",
                    executable_path="opencode",
                    settings_json='{"permission_mode":"native"}',
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                ModelGroup(
                    id=group_id,
                    name="agents-group",
                    kind="agent",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                ModelGroupMember(
                    id=member_id,
                    group_id=group_id,
                    member_index=0,
                    harness_profile_id=codex_profile_id,
                    model_id="gpt-5",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                PipelineTemplate(
                    id=tpl_id,
                    name="tpl-1",
                    schema_version="1.0.0",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                PipelineVersion(
                    id=ver_id,
                    template_id=tpl_id,
                    version_number=1,
                    schema_version="1.0.0",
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
                    idempotency_key="run-idem-0031",
                    project_id=project_id,
                    chat_id=chat_id,
                    pipeline_version_id=ver_id,
                    binding_id=bind_id,
                    state="running",
                    schema_version="1.0.0",
                    execution_hash="a" * 64,
                    policy_hash="b" * 64,
                    snapshot_json="{}",
                    resolved_settings_json="{}",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                HarnessProjectBinding(
                    id=proj_binding_id,
                    source_kind="codex",
                    harness_profile_id=codex_profile_id,
                    store_id="codex:default",
                    external_project_id="ext-proj-1",
                    name="existing-project",
                    canonical_path=str(tmp_path / "repo"),
                    local_project_id=project_id,
                    binding_status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                HarnessSessionIndex(
                    id=session_idx_id,
                    store_id="codex:default",
                    harness_kind="codex",
                    external_session_id="thread-existing-1",
                    cwd=str(tmp_path / "repo"),
                    title="Existing Codex Chat",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                TransferPreview(
                    id=preview_id,
                    checksum="c" * 64,
                    request_json="{}",
                    preview_json="{}",
                    expires_at=now + 3600,
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                TransferJob(
                    id=transfer_job_id,
                    operation="copy_chat",
                    mode="first_message_draft",
                    idempotency_key="transfer-idem-1",
                    request_hash="d" * 64,
                    preview_id=preview_id,
                    preview_checksum="c" * 64,
                    source_kind="codex",
                    source_profile_id=codex_profile_id,
                    source_store_id="codex:default",
                    target_kind="ide",
                    target_store_id="ide:local",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                TransferItem(
                    id=transfer_item_id,
                    job_id=transfer_job_id,
                    ordinal=0,
                    source_session_id="thread-existing-1",
                    source_title="Existing Codex Chat",
                    source_fingerprint="e" * 64,
                    operation_marker="marker-0031-1",
                    mode="first_message_draft",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()

        # Pre-0031 DB must reject 'antigravity' in harness_profiles.
        with Session(engine) as session:
            session.add(
                HarnessProfile(
                    id=_uid(),
                    name="Antigravity Pre-Migration",
                    harness_kind="antigravity",
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # Upgrade 0030 -> 0031.
        with engine.connect() as conn:
            command.upgrade(_alembic_config(conn), "0031_antigravity_harness")

        # Verify indexes and foreign keys survived table recreation.
        inspector = inspect(engine)
        hp_indexes = {ix["name"] for ix in inspector.get_indexes("harness_profiles")}
        assert "ix_harness_archived" in hp_indexes
        hp_uqs = {uq["name"] for uq in inspector.get_unique_constraints("harness_profiles")}
        assert "uq_harness_name" in hp_uqs

        pb_indexes = {ix["name"] for ix in inspector.get_indexes("harness_project_bindings")}
        assert {
            "ix_harness_project_bindings_local_project",
            "ix_harness_project_bindings_profile",
        }.issubset(pb_indexes)
        pb_fks = {
            (tuple(fk["constrained_columns"]), fk["referred_table"])
            for fk in inspector.get_foreign_keys("harness_project_bindings")
        }
        assert (("harness_profile_id",), "harness_profiles") in pb_fks
        assert (("local_project_id",), "projects") in pb_fks

        si_indexes = {ix["name"] for ix in inspector.get_indexes("harness_session_index")}
        assert {
            "ix_harness_session_index_store_cwd",
            "ix_harness_session_index_store_parent",
        }.issubset(si_indexes)

        mgm_fks = {
            (tuple(fk["constrained_columns"]), fk["referred_table"])
            for fk in inspector.get_foreign_keys("model_group_members")
        }
        assert (("harness_profile_id",), "harness_profiles") in mgm_fks

        # Verify all pre-existing rows survived intact.
        with Session(engine) as session:
            assert session.get(Project, project_id) is not None
            assert session.get(Chat, chat_id) is not None
            msg = session.get(Message, msg_id)
            assert msg is not None and msg.content == "Preserve across 0031 migration"
            assert session.get(HarnessProfile, codex_profile_id) is not None
            assert session.get(HarnessProfile, opencode_profile_id) is not None
            mgm = session.get(ModelGroupMember, member_id)
            assert mgm is not None and mgm.harness_profile_id == codex_profile_id
            run = session.get(Run, run_id)
            assert run is not None and run.state == "running"
            pb = session.get(HarnessProjectBinding, proj_binding_id)
            assert pb is not None and pb.harness_profile_id == codex_profile_id
            si = session.get(HarnessSessionIndex, session_idx_id)
            assert si is not None and si.title == "Existing Codex Chat"
            assert session.get(TransferJob, transfer_job_id) is not None
            assert session.get(TransferItem, transfer_item_id) is not None

        # Verify inserting 'antigravity' succeeds in all 3 tables.
        ag_profile_id = _uid()
        ag_binding_id = _uid()
        ag_session_id = _uid()
        with Session(engine) as session:
            session.add(
                HarnessProfile(
                    id=ag_profile_id,
                    name="Antigravity CLI",
                    harness_kind="antigravity",
                    executable_path="agy",
                    settings_json='{"client_variant":"cli"}',
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                HarnessProjectBinding(
                    id=ag_binding_id,
                    source_kind="antigravity",
                    harness_profile_id=ag_profile_id,
                    store_id="antigravity:cli:default",
                    external_project_id="ag-proj-1",
                    name="existing-project",
                    canonical_path=str(tmp_path / "repo"),
                    local_project_id=project_id,
                    binding_status="active",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.add(
                HarnessSessionIndex(
                    id=ag_session_id,
                    store_id="antigravity:cli:default",
                    harness_kind="antigravity",
                    external_session_id="ag-session-1",
                    cwd=str(tmp_path / "repo"),
                    title="Antigravity Session",
                    created_at=now,
                    updated_at=now,
                )
            )
            session.commit()

        # Verify invalid harness kind 'bogus' is still rejected by CHECK constraints.
        with Session(engine) as session:
            session.add(
                HarnessProfile(
                    id=_uid(),
                    name="Bogus Profile",
                    harness_kind="bogus",
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                HarnessProjectBinding(
                    id=_uid(),
                    source_kind="bogus",
                    store_id="bogus:store",
                    name="bogus",
                    canonical_path=str(tmp_path / "bogus"),
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

            session.add(
                HarnessSessionIndex(
                    id=_uid(),
                    store_id="bogus:store",
                    harness_kind="bogus",
                    external_session_id="bogus-1",
                    title="Bogus Session",
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # Downgrade must refuse while 'antigravity' rows exist.
        with engine.connect() as conn, pytest.raises(RuntimeError, match="antigravity"):
            command.downgrade(_alembic_config(conn), "0030_harness_transfers")

        # After removing antigravity rows, downgrade 0031 -> 0030 succeeds cleanly.
        with Session(engine) as session:
            session.delete(session.get(HarnessSessionIndex, ag_session_id))
            session.delete(session.get(HarnessProjectBinding, ag_binding_id))
            session.flush()
            session.delete(session.get(HarnessProfile, ag_profile_id))
            session.commit()

        with engine.connect() as conn:
            command.downgrade(_alembic_config(conn), "0030_harness_transfers")

        # Pre-existing rows remain intact and 'antigravity' is rejected again.
        with Session(engine) as session:
            assert session.get(HarnessProfile, codex_profile_id) is not None
            assert session.get(ModelGroupMember, member_id) is not None
            assert session.get(HarnessProjectBinding, proj_binding_id) is not None
            session.add(
                HarnessProfile(
                    id=_uid(),
                    name="Antigravity After Downgrade",
                    harness_kind="antigravity",
                    created_at=now,
                    updated_at=now,
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()

        # Re-upgrading 0030 -> 0031 also succeeds cleanly.
        with engine.connect() as conn:
            command.upgrade(_alembic_config(conn), "0031_antigravity_harness")
    finally:
        engine.dispose()


# ---------------------------------------------------------------------------
# 2. Schemas, TranscriptV1, and graph_schema
# ---------------------------------------------------------------------------


def test_schemas_accept_antigravity_and_transports() -> None:
    created = HarnessProfileCreate(
        name="Antigravity CLI",
        harness_kind="antigravity",
        settings={"client_variant": "cli"},
    )
    assert created.harness_kind == "antigravity"

    now = datetime.now(tz=UTC)
    profile = HarnessProfileSchema(
        id="p1",
        name="Antigravity CLI",
        harness_kind="antigravity",
        executable_path=None,
        settings={"client_variant": "cli"},
        catalog_models=[],
        catalog_fetched_at=None,
        catalog_ttl_seconds=900,
        last_test_status=None,
        last_test_at=None,
        archived=False,
        version=1,
        created_at=now,
        updated_at=now,
    )
    assert profile.harness_kind == "antigravity"

    for transport in ("antigravity_acp", "antigravity_app"):
        report = HarnessCapabilityReport(
            status="ok",
            transport=transport,
            capabilities={"session_resume": "unverified"},
        )
        assert report.transport == transport

    with pytest.raises(ValidationError):
        HarnessProfileCreate(name="Bad", harness_kind="bogus")  # type: ignore[arg-type]

    with pytest.raises(ValidationError):
        HarnessCapabilityReport(
            status="ok",
            transport="bogus",  # type: ignore[arg-type]
            capabilities={},
        )

    transcript = TranscriptV1(
        source_kind="antigravity",
        store_id="antigravity:cli:default",
        external_session_id="sess-1",
        title="Test",
    )
    assert transcript.source_kind == "antigravity"

    schemas = node_schemas()
    ag_schema = schemas["nodes"]["AgentTask"]["properties"]["config"]["properties"][
        "harness_settings"
    ]["properties"]["antigravity"]
    assert ag_schema["properties"]["permission_mode"]["enum"] == [
        "default",
        "accept-edits",
        "plan",
        "bypass",
    ]
    assert ag_schema["properties"]["auto_approve"] == {"type": "boolean"}
    assert ag_schema["properties"]["sandbox"] == {"type": "boolean"}


# ---------------------------------------------------------------------------
# 3. Native credentials fingerprinting
# ---------------------------------------------------------------------------


def test_native_credentials_distinct_per_kind_and_isolated_from_opencode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("CODEX_HOME", str(fake_home / ".codex"))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local/share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(fake_home / ".config"))
    monkeypatch.setenv("GEMINI_DIR", str(fake_home / ".gemini"))

    fp_codex = native_credentials.fingerprint("codex", None)
    fp_opencode = native_credentials.fingerprint("opencode", None)
    fp_ag = native_credentials.fingerprint("antigravity", None)

    assert len({fp_codex, fp_opencode, fp_ag}) == 3

    # Changing OpenCode XDG auth must NOT change Antigravity's fingerprint.
    opencode_auth = fake_home / ".local/share/opencode/auth.json"
    opencode_auth.parent.mkdir(parents=True)
    opencode_auth.write_text('{"token":"dummy"}', encoding="utf-8")

    assert native_credentials.fingerprint("opencode", None) != fp_opencode
    assert native_credentials.fingerprint("antigravity", None) == fp_ag

    # Changing Antigravity settings/MCP config changes Antigravity ONLY.
    ag_settings = fake_home / ".gemini/antigravity-cli/settings.json"
    ag_settings.parent.mkdir(parents=True)
    ag_settings.write_text('{"theme":"dark"}', encoding="utf-8")

    fp_ag_after_settings = native_credentials.fingerprint("antigravity", None)
    assert fp_ag_after_settings != fp_ag
    assert native_credentials.fingerprint("codex", None) == fp_codex

    # Explicit non-secret config fields also partition fingerprints.
    fp_ag_cli = native_credentials.fingerprint(
        "antigravity",
        None,
        settings={"client_variant": "cli", "gemini_dir": str(fake_home / ".gemini")},
    )
    fp_ag_app = native_credentials.fingerprint(
        "antigravity",
        None,
        settings={
            "client_variant": "app",
            "app_data_dir": str(fake_home / "AppData/Roaming/Antigravity"),
            "ls_address": "127.0.0.1:4321",
        },
    )
    assert fp_ag_cli != fp_ag_app

    with pytest.raises(ValueError, match="Unsupported harness kind"):
        native_credentials.fingerprint("bogus", None)


# ---------------------------------------------------------------------------
# 4. Model catalog parameter mapping
# ---------------------------------------------------------------------------


def test_model_catalog_parameters_for_antigravity_not_opencode() -> None:
    meta = {"gemini-2.5-pro": {"reasoning_efforts": ["low", "medium", "high"]}}
    assert parameters_for("codex", "gemini-2.5-pro", {"reasoning_effort": "high"}, meta) == {
        "effort": "high"
    }
    assert parameters_for("opencode", "gemini-2.5-pro", {"reasoning_effort": "high"}, meta) == {
        "variant": "high"
    }
    assert parameters_for("antigravity", "gemini-2.5-pro", {"reasoning_effort": "high"}, meta) == {
        "effort": "high"
    }
    assert parameters_for("antigravity", "gemini-2.5-pro", {}, meta) == {}

    with pytest.raises(AppError) as exc:
        parameters_for("bogus", "gemini-2.5-pro", {"reasoning_effort": "high"}, meta)
    assert exc.value.code == "configuration_invalid"
    assert exc.value.status == 422


# ---------------------------------------------------------------------------
# 5. Harness discovery (CLI + App variants & diagnostics)
# ---------------------------------------------------------------------------


def test_harness_discovery_finds_antigravity_cli_and_app_and_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_home = tmp_path / "home"
    fake_local = tmp_path / "localappdata"
    fake_appdata = tmp_path / "appdata"
    fake_home.mkdir()
    fake_local.mkdir()
    fake_appdata.mkdir()

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.setenv("APPDATA", str(fake_appdata))
    monkeypatch.setattr(harness_discovery.shutil, "which", lambda _cmd: None)

    # Absent case: no antigravity in discover_executables, clean diagnostics in variants.
    assert "antigravity" not in harness_discovery.discover_executables()
    missing = harness_discovery.discover_antigravity_variants()
    assert missing["cli"]["executable_path"] is None
    assert missing["cli"]["version"] is None
    assert missing["cli"]["diagnostic"]
    assert missing["app"]["executable_path"] is None
    assert missing["app"]["app_executable_path"] is None
    assert missing["app"]["diagnostic"]

    # Create fake CLI binary + agy.version.json and fake App binaries + package.json.
    cli_bin = fake_home / ".gemini/bin/agy.exe"
    cli_bin.parent.mkdir(parents=True)
    cli_bin.write_bytes(b"fake-agy")
    (cli_bin.parent / "agy.version.json").write_text(
        json.dumps({"version": "1.4.2"}), encoding="utf-8"
    )

    app_root = fake_local / "Programs/Antigravity"
    app_exe = app_root / "Antigravity.exe"
    app_ls = app_root / "resources/bin/language_server.exe"
    app_pkg = app_root / "resources/app/package.json"
    app_ls.parent.mkdir(parents=True)
    app_pkg.parent.mkdir(parents=True)
    app_exe.write_bytes(b"fake-app")
    app_ls.write_bytes(b"fake-ls")
    app_pkg.write_text(json.dumps({"version": "2.33.0"}), encoding="utf-8")

    valid_bins = {cli_bin, app_exe, app_ls}
    monkeypatch.setattr(
        harness_discovery, "native_executable", lambda p: p.is_file() and p in valid_bins
    )

    discovered = harness_discovery.discover_executables()
    assert discovered["antigravity"] == str(cli_bin.resolve())

    variants = harness_discovery.discover_antigravity_variants()
    assert variants["cli"]["executable_path"] == str(cli_bin.resolve())
    assert variants["cli"]["version"] == "1.4.2"
    assert variants["cli"]["diagnostic"] is None
    assert variants["app"]["executable_path"] == str(app_ls.resolve())
    assert variants["app"]["app_executable_path"] == str(app_exe.resolve())
    assert variants["app"]["version"] == "2.33.0"
    assert variants["app"]["diagnostic"] is None

    # App.exe present without language_server.exe produces targeted diagnostic.
    app_ls.unlink()
    partial = harness_discovery.discover_antigravity_variants()
    assert partial["app"]["executable_path"] is None
    assert partial["app"]["app_executable_path"] == str(app_exe.resolve())
    assert partial["app"]["diagnostic"] and "language_server.exe" in partial["app"]["diagnostic"]


def test_resolve_installation_explicit_per_kind_and_npm_shim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wrapper = tmp_path / "agy.cmd"
    wrapper.write_text("must never execute", encoding="utf-8")
    native = tmp_path / "node_modules/@google/antigravity/bin/agy.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"fake-agy")

    monkeypatch.setattr(harness_discovery, "native_executable", lambda p: p == native)
    assert harness_discovery.resolve_installation("antigravity", wrapper) == native.resolve()
    assert harness_discovery.resolve_installation("codex", wrapper) is None
    assert harness_discovery.resolve_installation("opencode", wrapper) is None
    assert harness_discovery.resolve_installation("bogus", wrapper) is None
