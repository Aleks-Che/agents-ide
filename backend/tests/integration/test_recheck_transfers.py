"""Regression tests for Recheck Defects A, B, D, and E in harness transfers."""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from sqlalchemy.orm import Session, sessionmaker

from agents_ide.adapters.catalog import (
    CatalogActivity,
    CatalogAdapterRegistry,
    CatalogImportMessage,
    CatalogImportResult,
    CatalogMessage,
    CatalogMessagePart,
    CatalogNotFoundError,
    CatalogPage,
    CatalogProject,
    CatalogSession,
    CatalogTransportError,
    CatalogTurnResult,
    CatalogUnsupportedError,
    CatalogVerificationResult,
    HarnessCatalogAdapter,
    SourceKind,
    TransferMode,
    compute_store_id,
)
from agents_ide.config import Settings
from agents_ide.domain.transcript import (
    TranscriptMessage,
    TranscriptPart,
    TranscriptRedaction,
    TranscriptV1,
    apply_redactions_detailed,
    scan_secrets,
)
from agents_ide.engine.transfer_worker import claim_transfer_job, dispatch_transfer_once
from agents_ide.errors import AppError
from agents_ide.persistence.database import create_database, migrate
from agents_ide.persistence.models import (
    HarnessProfile,
    HarnessProjectBinding,
    Project,
    TransferJob,
)
from agents_ide.security.filesystem import prepare_data_dir
from agents_ide.security.native_credentials import fingerprint
from agents_ide.services.harness_capabilities import _store_fingerprint
from agents_ide.services.transfers import (
    TransferCreateRequest,
    TransferPreviewRequest,
    create_transfer,
    get_transfer,
    perform_transfer_action,
    preview_transfer,
)


@dataclass
class _StoredSession:
    session: CatalogSession
    messages: list[CatalogMessage] = field(default_factory=list)
    injected_context: list[str] = field(default_factory=list)
    turns_sent: list[str] = field(default_factory=list)
    children: list[str] = field(default_factory=list)
    child_list_complete: bool = True
    activity: CatalogActivity = field(default_factory=lambda: CatalogActivity(active=False))
    marker: str | None = None
    visible_in_listing: bool = True


class _RecheckFakeCatalogAdapter(HarnessCatalogAdapter):
    """Stateful fake adapter with archive hooks, transport faults, and status injection."""

    def __init__(
        self,
        kind: Literal["codex", "opencode"],
        store_key: str,
        *,
        supports_full_import: bool = True,
    ) -> None:
        self._kind: SourceKind = kind
        self._store_id = compute_store_id(kind, home_dir=store_key, data_dir=store_key)
        self.supports_full_import = supports_full_import
        self.projects: dict[str, CatalogProject] = {}
        self.sessions: dict[str, _StoredSession] = {}
        self._lock = threading.Lock()
        self.import_calls = 0
        self.verify_calls = 0
        self.send_turn_calls = 0
        self.find_by_marker_calls = 0
        self.on_after_archive: Callable[[str], None] | None = None
        self.send_turn_handler: Callable[[str, str], CatalogTurnResult] | None = None

    def store_id(self) -> str:
        return self._store_id

    def source_kind(self) -> SourceKind:
        return self._kind

    def clear_markers(self) -> None:
        for stored in self.sessions.values():
            stored.marker = None

    def seed_session(
        self,
        sid: str,
        *,
        title: str,
        cwd: str,
        messages: list[CatalogMessage],
        project_id: str | None = None,
        parent_session_id: str | None = None,
        session_kind: Literal["main", "branch", "service"] = "main",
        archived: bool = False,
        children: list[str] | None = None,
        child_list_complete: bool = True,
        activity: CatalogActivity | None = None,
    ) -> CatalogSession:
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind=session_kind,
            cwd=cwd,
            title=title,
            archived=archived,
            created_at=now,
            updated_at=now,
            message_count=len(messages),
            version=1,
            metadata={"store_id": self._store_id},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            messages=list(messages),
            children=list(children or []),
            child_list_complete=child_list_complete,
            activity=activity or CatalogActivity(active=False),
        )
        return sess

    def list_projects(
        self, cursor: str | None = None, limit: int = 50
    ) -> CatalogPage[CatalogProject]:
        return CatalogPage(items=list(self.projects.values())[:limit])

    def create_project(
        self, name: str, roots: list[str], idempotency_key: str
    ) -> CatalogProject | None:
        pid = f"{self._kind}-proj-{uuid.uuid4().hex[:8]}"
        canonical = str(Path(roots[0]).resolve())
        proj = CatalogProject(
            external_project_id=pid,
            name=name,
            canonical_path=canonical,
            roots=[canonical],
            source_kind=self._kind,
            store_id=self._store_id,
        )
        self.projects[pid] = proj
        return proj

    def list_sessions(
        self,
        *,
        project_id: str | None = None,
        cwd: str | None = None,
        archived: bool = False,
        cursor: str | None = None,
        limit: int = 50,
    ) -> CatalogPage[CatalogSession]:
        offset = int(cursor) if cursor is not None else 0
        matched: list[CatalogSession] = []
        for stored in self.sessions.values():
            s = stored.session
            if s.archived != archived or not stored.visible_in_listing:
                continue
            if project_id is not None and s.external_project_id != project_id:
                continue
            if cwd is not None and s.cwd and Path(s.cwd).resolve() != Path(cwd).resolve():
                continue
            matched.append(s)
        chunk = matched[offset : offset + limit]
        has_more = offset + limit < len(matched)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

    def get_session(self, session_id: str) -> CatalogSession | None:
        stored = self.sessions.get(session_id)
        return stored.session if stored else None

    def list_messages(
        self, session_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> CatalogPage[CatalogMessage]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        offset = int(cursor) if cursor is not None else 0
        chunk = stored.messages[offset : offset + limit]
        has_more = offset + limit < len(stored.messages)
        return CatalogPage(
            items=chunk,
            next_cursor=str(offset + len(chunk)) if has_more else None,
            has_more=has_more,
        )

    def read_all_messages(
        self, session_id: str, *, max_pages: int = 500
    ) -> tuple[CatalogSession, list[CatalogMessage], list[dict[str, Any]]]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        return stored.session, list(stored.messages), []

    def create_session(
        self,
        *,
        cwd: str,
        title: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        marker: str | None = None,
    ) -> CatalogSession:
        sid = f"{self._kind}-ses-{uuid.uuid4().hex[:10]}"
        now = time.time()
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind="main",
            cwd=cwd,
            title=title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=0,
            version=1,
            metadata={"marker": marker} if marker else {},
        )
        self.sessions[sid] = _StoredSession(
            session=sess,
            marker=marker,
            visible_in_listing=self._kind != "codex",
        )
        return sess

    def send_turn(
        self, session_id: str, text: str, *, model: str | None = None
    ) -> CatalogTurnResult:
        with self._lock:
            self.send_turn_calls += 1
        if self.send_turn_handler is not None:
            return self.send_turn_handler(session_id, text)
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.turns_sent.append(text)
        stored.visible_in_listing = True
        now = time.time()
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"u-{uuid.uuid4().hex[:6]}",
                role="user",
                created_at=now,
                parts=[CatalogMessagePart(type="text", text=text)],
            )
        )
        stored.messages.append(
            CatalogMessage(
                ordinal=len(stored.messages),
                external_id=f"a-{uuid.uuid4().hex[:6]}",
                role="assistant",
                created_at=now + 0.01,
                parts=[CatalogMessagePart(type="text", text="Assistant reply")],
            )
        )
        stored.session.message_count = len(stored.messages)
        return CatalogTurnResult(
            turn_id=f"turn-{uuid.uuid4().hex[:8]}",
            session_id=session_id,
            status="completed",
            assistant_text="Assistant reply",
        )

    def import_transcript(
        self,
        *,
        cwd: str,
        title: str,
        messages: list[CatalogImportMessage],
        marker: str,
        parent_session_id: str | None = None,
        project_id: str | None = None,
        conflict_resolution: str = "suffix",
    ) -> CatalogImportResult:
        if not self.supports_full_import:
            raise CatalogUnsupportedError("import_unsupported", "Full import unsupported")
        self.import_calls += 1
        sid = f"{self._kind}-imp-{uuid.uuid4().hex[:10]}"
        now = time.time()
        stored_msgs = [
            CatalogMessage(
                ordinal=idx,
                external_id=f"m-{idx}-{uuid.uuid4().hex[:6]}",
                role=m.role,
                created_at=m.created_at or (now + idx * 0.001),
                parts=(
                    list(m.parts) if m.parts else [CatalogMessagePart(type="text", text=m.text)]
                ),
            )
            for idx, m in enumerate(messages)
        ]
        sess = CatalogSession(
            external_session_id=sid,
            external_project_id=project_id,
            parent_session_id=parent_session_id,
            session_kind="main",
            cwd=cwd,
            title=title,
            archived=False,
            created_at=now,
            updated_at=now,
            message_count=len(stored_msgs),
            version=1,
            metadata={"marker": marker},
        )
        self.sessions[sid] = _StoredSession(session=sess, messages=stored_msgs, marker=marker)
        return CatalogImportResult(
            target_session_id=sid,
            target_title=title,
            target_cwd=cwd,
            mode="full_import",
            visible_in_target_client=True,
            marker=marker,
            metadata={"message_count": len(stored_msgs)},
        )

    def inject_context(
        self,
        *,
        session_id: str,
        context_text: str,
        description: str,
        messages: list[CatalogImportMessage] | None = None,
    ) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.injected_context.append(context_text)
        return {"session_id": session_id, "injected": True}

    def verify_session(
        self,
        *,
        session_id: str,
        expected_cwd: str | None,
        expected_messages: list[CatalogImportMessage],
        mode: TransferMode,
    ) -> CatalogVerificationResult:
        self.verify_calls += 1
        stored = self.sessions.get(session_id)
        if stored is None:
            return CatalogVerificationResult(
                passed=False,
                target_session_id=session_id,
                target_cwd=None,
                actual_count=0,
                expected_count=len(expected_messages),
                mismatches=["session_not_found"],
                visible_in_listing=False,
                checked_via_separate_connection=True,
            )
        mismatches: list[str] = []
        if (
            expected_cwd
            and stored.session.cwd
            and Path(expected_cwd).resolve() != Path(stored.session.cwd).resolve()
        ):
            mismatches.append("cwd_mismatch")
        if mode == "full_import":
            if len(stored.messages) != len(expected_messages):
                mismatches.append("count_mismatch")
            else:
                for idx, (exp, act) in enumerate(
                    zip(expected_messages, stored.messages, strict=True)
                ):
                    if exp.role != act.role or exp.text != act.text:
                        mismatches.append(f"msg_mismatch:{idx}")
        return CatalogVerificationResult(
            passed=len(mismatches) == 0,
            target_session_id=session_id,
            target_cwd=stored.session.cwd,
            actual_count=len(stored.messages),
            expected_count=len(expected_messages),
            mismatches=mismatches,
            visible_in_listing=stored.visible_in_listing,
            checked_via_separate_connection=True,
        )

    def find_by_marker(
        self, *, marker: str, cwd: str | None = None, title: str | None = None
    ) -> CatalogSession | None:
        self.find_by_marker_calls += 1
        for stored in self.sessions.values():
            if stored.marker == marker:
                return stored.session
        return None

    def list_dependent_children(self, session_id: str) -> tuple[list[str], bool]:
        stored = self.sessions.get(session_id)
        if stored is None:
            return [], False
        return list(stored.children), stored.child_list_complete

    def check_activity(self, session_id: str) -> CatalogActivity:
        stored = self.sessions.get(session_id)
        if stored is None:
            return CatalogActivity(active=False, known=False, reason="not_found")
        return stored.activity

    def archive_session(
        self, session_id: str, *, expected_version: int | None = None
    ) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = True
        if self.on_after_archive is not None:
            self.on_after_archive(session_id)
        return {"session_id": session_id, "archived": True, "archived_children": []}

    def unarchive_session(self, session_id: str) -> dict[str, Any]:
        stored = self.sessions.get(session_id)
        if stored is None:
            raise CatalogNotFoundError("session_not_found", "Session not found")
        stored.session.archived = False
        return {"session_id": session_id, "archived": False}

    def close(self) -> None:
        return None


def _caps_with_guard() -> dict[str, str]:
    return {
        "list_projects": "verified",
        "create_project": "verified",
        "list_sessions": "verified",
        "read_history": "verified",
        "create_session": "verified",
        "import_with_roles": "verified",
        "context_handoff": "verified",
        "first_message_draft": "verified",
        "archive_session": "verified",
        "restore_session": "verified",
        "concurrent_write_guard": "verified",
    }


def _caps_without_guard() -> dict[str, str]:
    caps = _caps_with_guard()
    caps.pop("concurrent_write_guard")
    return caps


def _make_env(tmp_path: Path) -> tuple[Settings, sessionmaker[Session], Path]:
    data_dir = tmp_path / "data"
    prepare_data_dir(data_dir)
    settings = Settings(data_dir=data_dir)
    migrate(settings)
    engine = create_database(settings)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    ws = tmp_path / "workspace"
    ws.mkdir(parents=True, exist_ok=True)
    return settings, factory, ws


def _seed_profile(
    session: Session,
    *,
    name: str,
    kind: Literal["codex", "opencode"],
    transfer_caps: dict[str, str],
    settings_dict: dict[str, Any] | None = None,
) -> HarnessProfile:
    pid = uuid.uuid4().hex
    exe = f"{kind}.exe"
    settings_json = json.dumps(settings_dict or {})
    report_payload = {
        "fingerprint": fingerprint(kind, exe),
        "store_fingerprint": _store_fingerprint(kind, settings_json),
        "report": {
            "status": "ok",
            "transport": "acp" if kind == "opencode" else "codex_app_server",
            "capabilities": {"initialize": "verified"},
            "transfer_capabilities": transfer_caps,
            "transfer_notes": [],
            "transfer_verified_at": time.time(),
        },
    }
    profile = HarnessProfile(
        id=pid,
        name=name,
        harness_kind=kind,
        executable_path=exe,
        settings_json=settings_json,
        capability_report_json=json.dumps(report_payload),
        created_at=time.time(),
        updated_at=time.time(),
    )
    session.add(profile)
    session.commit()
    return profile


def _run_worker(
    factory: sessionmaker[Session],
    data_dir: Path,
    registry: CatalogAdapterRegistry,
    job_id: str,
) -> None:
    claim = claim_transfer_job(factory, "worker-recheck", job_id=job_id)
    assert claim is not None
    dispatch_transfer_once(factory, data_dir, claim, registry=registry)


def _msg(ordinal: int, role: Literal["user", "assistant"], text: str) -> CatalogMessage:
    return CatalogMessage(
        ordinal=ordinal,
        external_id=f"m-{ordinal}",
        role=role,
        created_at=1_700_000_000.0 + ordinal,
        parts=[CatalogMessagePart(type="text", text=text)],
    )


# ---------------------------------------------------------------------------
# Defect A: Stable Snapshot-Anchored Secret Finding IDs & Strict Redaction
# ---------------------------------------------------------------------------


def test_defect_a_sequential_redaction_different_lengths_and_identical_secrets(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    src_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-a-src"))
    dst_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-a-dst"))

    key_1 = "sk-proj-FIRSTSECRETKEY1234567890abcdef"
    key_2 = "ghp_SECONDSECRETKEY1234567890abcdefghij"
    dup_key = "AKIAIOSFODNN7EXAMPLE"

    src_adapter.seed_session(
        "s-secrets",
        title="Secrets Chat",
        cwd=str(ws),
        messages=[
            _msg(0, "user", f"First: {key_1} and Second: {key_2}"),
            _msg(1, "user", f"Primary AWS={dup_key}; Backup AWS={dup_key}"),
            _msg(2, "assistant", "Received."),
        ],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_caps_with_guard()
        )
        dst_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_caps_with_guard()
        )

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, src_adapter)
    registry.register_override(dst_prof.id, dst_adapter)

    with factory() as session:
        # Step 1: Initial preview detects all 4 secrets (2 different lengths + 2 identical)
        prev1 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-secrets"],
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert prev1.blocked is False
        findings1 = prev1.items[0].secret_findings
        assert len(findings1) == 4
        f_key1 = next(f for f in findings1 if f.kind == "openai_api_key")
        f_key2 = next(f for f in findings1 if f.kind == "github_token")
        f_dups = [f for f in findings1 if f.kind == "aws_access_key"]
        assert len(f_dups) == 2
        assert f_dups[0].finding_id != f_dups[1].finding_id

        # Step 2: Redact secret #1 with a custom mask of DIFFERENT length + first duplicate
        custom_mask = "[CUSTOM_REPLACEMENT_MUCH_LONGER_THAN_SHORT_MASK_0001]"
        prev2 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-secrets"],
                redactions={
                    "s-secrets": [
                        TranscriptRedaction(
                            message_ordinal=f_key1.message_ordinal,
                            part_index=f_key1.part_index,
                            finding_id=f_key1.finding_id,
                            replacement_text=custom_mask,
                        )
                    ]
                },
                redact_finding_ids={"s-secrets": [f_dups[0].finding_id]},
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert prev2.blocked is False
        remaining_ids = [f.finding_id for f in prev2.items[0].secret_findings]
        # Finding IDs for remaining secrets MUST stay identical to original snapshot!
        assert remaining_ids == [f_key2.finding_id, f_dups[1].finding_id]

        # Step 3: Now click "Hide all" -> send remaining IDs alongside previous redactions
        prev3 = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-secrets"],
                redactions={
                    "s-secrets": [
                        TranscriptRedaction(
                            message_ordinal=f_key1.message_ordinal,
                            part_index=f_key1.part_index,
                            finding_id=f_key1.finding_id,
                            replacement_text=custom_mask,
                        )
                    ]
                },
                redact_finding_ids={
                    "s-secrets": [f_dups[0].finding_id, f_key2.finding_id, f_dups[1].finding_id]
                },
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert prev3.blocked is False
        assert prev3.items[0].secret_findings == []

        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev3.preview_id,
                preview_checksum=prev3.checksum,
                idempotency_key=f"idem-a-{uuid.uuid4().hex}",
                mode="full_import",
            ),
            data_dir=settings.data_dir,
        )

    _run_worker(factory, settings.data_dir, registry, job.id)

    with factory() as session:
        done = get_transfer(session, job.id, data_dir=settings.data_dir)
        assert done.state == "completed"
        target_sid = done.items[0].target_session_id
        assert target_sid is not None

    _, copied_msgs, _ = dst_adapter.read_all_messages(target_sid)
    copied_blob = "\n".join(m.text for m in copied_msgs)
    assert key_1 not in copied_blob
    assert key_2 not in copied_blob
    assert dup_key not in copied_blob
    assert custom_mask in copied_blob
    assert "[REDACTED]" in copied_blob


def test_defect_a_unknown_or_stale_finding_id_blocks_preview_and_strict_raises(
    tmp_path: Path,
) -> None:
    # Unit verification of apply_redactions_detailed + strict=True
    t = TranscriptV1(
        source_kind="ide",
        store_id="ide:local",
        external_session_id="s-1",
        title="Strict Test",
        messages=[
            TranscriptMessage(
                ordinal=0,
                role="user",
                parts=[
                    TranscriptPart(
                        type="text",
                        text="Key: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456",
                    )
                ],
            )
        ],
    )
    findings = scan_secrets(t)
    assert len(findings) == 1

    redacted, applied, unapplied = apply_redactions_detailed(
        t,
        [],
        redact_finding_ids=[findings[0].finding_id, "stale_id_0000001"],
        strict=False,
    )
    assert applied == [findings[0].finding_id]
    assert unapplied == ["stale_id_0000001"]
    assert "sk-proj-" not in (redacted.messages[0].parts[0].text or "")

    with pytest.raises(ValueError, match="stale_id_0000001"):
        apply_redactions_detailed(
            t,
            [],
            redact_finding_ids=["stale_id_0000001"],
            strict=True,
        )

    # Integration verification: preview_transfer blocks launch when finding_id cannot be applied!
    settings, factory, ws = _make_env(tmp_path)
    src_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-stale-src"))
    dst_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-stale-dst"))
    src_adapter.seed_session(
        "s-stale",
        title="Stale ID Chat",
        cwd=str(ws),
        messages=[_msg(0, "user", "Token: sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ123456")],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_caps_with_guard()
        )
        dst_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_caps_with_guard()
        )

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, src_adapter)
    registry.register_override(dst_prof.id, dst_adapter)

    with factory() as session:
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-stale"],
                redact_finding_ids={"s-stale": ["deadbeef00000000"]},
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert prev.blocked is True
        assert "redaction_not_applied:deadbeef00000000" in prev.block_reasons
        assert any(
            loss.code == "redaction_not_applied" and loss.severity == "blocking"
            for loss in prev.items[0].losses
        )

        with pytest.raises(AppError) as exc_info:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=prev.preview_id,
                    preview_checksum=prev.checksum,
                    idempotency_key=f"idem-stale-{uuid.uuid4().hex}",
                    mode="full_import",
                ),
                data_dir=settings.data_dir,
            )
        assert exc_info.value.status == 422
        assert exc_info.value.code == "transfer_blocked"


# ---------------------------------------------------------------------------
# Defect B: concurrent_write_guard Gating & Per-Item Live Pre-Archive Check
# ---------------------------------------------------------------------------


def test_defect_b_non_ide_without_concurrent_write_guard_blocks_move_allows_copy(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    src_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-noguard-src"))
    dst_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-noguard-dst"))
    src_adapter.seed_session(
        "s-ng-1",
        title="Unprotected Source Chat",
        cwd=str(ws),
        messages=[_msg(0, "user", "Hello"), _msg(1, "assistant", "Hi")],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC NoGuard", kind="opencode", transfer_caps=_caps_without_guard()
        )
        dst_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_caps_without_guard()
        )

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, src_adapter)
    registry.register_override(dst_prof.id, dst_adapter)

    with factory() as session:
        # move_chat is NOT eligible without concurrent_write_guard="verified"
        move_prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-ng-1"],
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert move_prev.archive_eligible is False
        assert "source_lacks_concurrent_write_guard" in move_prev.archive_block_reasons

        with pytest.raises(AppError) as exc_info:
            create_transfer(
                session,
                TransferCreateRequest(
                    preview_id=move_prev.preview_id,
                    preview_checksum=move_prev.checksum,
                    idempotency_key=f"idem-ng-move-{uuid.uuid4().hex}",
                    mode="full_import",
                ),
                data_dir=settings.data_dir,
            )
        assert exc_info.value.status == 422
        assert exc_info.value.code == "move_not_eligible"

        # copy_chat IS allowed
        copy_prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="copy_chat",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-ng-1"],
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert copy_prev.blocked is False
        copy_job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=copy_prev.preview_id,
                preview_checksum=copy_prev.checksum,
                idempotency_key=f"idem-ng-copy-{uuid.uuid4().hex}",
                mode="full_import",
            ),
            data_dir=settings.data_dir,
        )

    _run_worker(factory, settings.data_dir, registry, copy_job.id)
    with factory() as session:
        done = get_transfer(session, copy_job.id, data_dir=settings.data_dir)
        assert done.state == "completed"

        # confirm_archive also rejects with 422 archive_capability_unverified without guard!
        now = time.time()
        guard_job_id = uuid.uuid4().hex
        session.add(
            TransferJob(
                id=guard_job_id,
                operation="move_chat",
                mode="full_import",
                format_version="TranscriptV1",
                idempotency_key=f"idem-ng-confirm-{uuid.uuid4().hex}",
                request_hash="c" * 64,
                preview_id="prev-ng",
                preview_checksum="d" * 64,
                source_kind="opencode",
                source_profile_id=src_prof.id,
                source_store_id=src_adapter.store_id(),
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                target_store_id=dst_adapter.store_id(),
                source_workspace_path=str(ws),
                target_workspace_path=str(ws),
                options_json="{}",
                state="awaiting_archive_confirmation",
                state_version=1,
                created_at=now,
                updated_at=now,
            )
        )
        session.commit()

        with pytest.raises(AppError) as confirm_exc:
            perform_transfer_action(
                session,
                guard_job_id,
                action="confirm_archive",
                expected_version=1,
                registry=registry,
                data_dir=settings.data_dir,
            )
        assert confirm_exc.value.status == 422
        assert confirm_exc.value.code == "archive_capability_unverified"
        assert "source_lacks_concurrent_write_guard" in (
            confirm_exc.value.details.get("reasons", [])
            if isinstance(confirm_exc.value.details, dict)
            else []
        )


@pytest.mark.parametrize(
    ("mutation_kind", "expected_block_reason"),
    [
        ("source_mutated", "source_changed_before_archive"),
        ("target_deleted", "target_copy_verification_failed"),
        ("source_active", "source_active_before_archive"),
    ],
)
def test_defect_b_per_item_live_recheck_during_batch_archive(
    tmp_path: Path,
    mutation_kind: str,
    expected_block_reason: str,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    src_adapter = _RecheckFakeCatalogAdapter(
        "opencode", str(tmp_path / f"oc-b-src-{mutation_kind}")
    )
    dst_adapter = _RecheckFakeCatalogAdapter(
        "opencode", str(tmp_path / f"oc-b-dst-{mutation_kind}")
    )

    src_adapter.seed_session(
        "s-1",
        title="Batch Chat 1",
        cwd=str(ws),
        messages=[_msg(0, "user", "Chat 1 prompt"), _msg(1, "assistant", "Chat 1 reply")],
    )
    src_adapter.seed_session(
        "s-2",
        title="Batch Chat 2",
        cwd=str(ws),
        messages=[_msg(0, "user", "Chat 2 prompt"), _msg(1, "assistant", "Chat 2 reply")],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_caps_with_guard()
        )
        dst_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_caps_with_guard()
        )

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, src_adapter)
    registry.register_override(dst_prof.id, dst_adapter)

    with factory() as session:
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_chats",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-1", "s-2"],
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert prev.archive_eligible is True
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key=f"idem-b-{mutation_kind}-{uuid.uuid4().hex}",
                mode="full_import",
            ),
            data_dir=settings.data_dir,
        )

    _run_worker(factory, settings.data_dir, registry, job.id)

    with factory() as session:
        ready = get_transfer(session, job.id, data_dir=settings.data_dir)
        assert ready.state == "awaiting_archive_confirmation"
        target_sid_2 = next(
            it.target_session_id for it in ready.items if it.source_session_id == "s-2"
        )
        assert target_sid_2 is not None

    # Hook fires IMMEDIATELY AFTER s-1 is archived and BEFORE s-2 is archived!
    def _mutate_between_items(archived_sid: str) -> None:
        if archived_sid != "s-1":
            return
        if mutation_kind == "source_mutated":
            stored2 = src_adapter.sessions["s-2"]
            stored2.messages.append(_msg(2, "user", "Concurrent new message during archive"))
            stored2.session.message_count = len(stored2.messages)
        elif mutation_kind == "target_deleted":
            dst_adapter.sessions.pop(target_sid_2, None)
        elif mutation_kind == "source_active":
            src_adapter.sessions["s-2"].activity = CatalogActivity(
                active=True, has_open_approval=False, reason="concurrent_turn", known=True
            )

    src_adapter.on_after_archive = _mutate_between_items

    with factory() as session:
        confirmed = perform_transfer_action(
            session,
            job.id,
            action="confirm_archive",
            expected_version=ready.state_version,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert confirmed.state == "partial_failure"
        item1 = next(it for it in confirmed.items if it.source_session_id == "s-1")
        item2 = next(it for it in confirmed.items if it.source_session_id == "s-2")
        assert item1.archive_state == "archived"
        assert item2.archive_state == "blocked"
        assert item2.archive_block_reason == expected_block_reason

        # s-1 archived, s-2 MUST STILL BE ACTIVE!
        assert src_adapter.sessions["s-1"].session.archived is True
        assert src_adapter.sessions["s-2"].session.archived is False

        assert len(confirmed.summary["archived_items"]) == 1
        assert confirmed.summary["archived_items"][0]["source_session_id"] == "s-1"
        assert len(confirmed.summary["archive_failed_items"]) == 1
        assert confirmed.summary["archive_failed_items"][0]["source_session_id"] == "s-2"
        assert confirmed.summary["archive_failed_items"][0]["reason"] == expected_block_reason

        # User can restore originals cleanly -> s-1 restored, s-2 untouched active!
        restored = perform_transfer_action(
            session,
            job.id,
            action="restore_originals",
            expected_version=confirmed.state_version,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert restored.state == "restored"
        assert src_adapter.sessions["s-1"].session.archived is False
        assert src_adapter.sessions["s-2"].session.archived is False


# ---------------------------------------------------------------------------
# Defect D: Split draft_send vs session_create Reconciliation + Status/Timeout
# ---------------------------------------------------------------------------


def _setup_draft_ready_job(
    tmp_path: Path, suffix: str
) -> tuple[
    Settings,
    sessionmaker[Session],
    CatalogAdapterRegistry,
    _RecheckFakeCatalogAdapter,
    _RecheckFakeCatalogAdapter,
    str,
    int,
    str,
]:
    settings, factory, ws = _make_env(tmp_path)
    src_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / f"oc-d-src-{suffix}"))
    dst_adapter = _RecheckFakeCatalogAdapter(
        "codex", str(tmp_path / f"cx-d-dst-{suffix}"), supports_full_import=False
    )
    src_adapter.seed_session(
        "s-draft",
        title="Draft Handoff Chat",
        cwd=str(ws),
        messages=[_msg(0, "user", "Summarize architecture"), _msg(1, "assistant", "Done.")],
    )

    dst_caps = _caps_without_guard()
    dst_caps["import_with_roles"] = "unsupported"

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_caps_with_guard()
        )
        dst_prof = _seed_profile(session, name="Codex Dst", kind="codex", transfer_caps=dst_caps)

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, src_adapter)
    registry.register_override(dst_prof.id, dst_adapter)

    with factory() as session:
        prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="continue_in",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="codex",
                target_profile_id=dst_prof.id,
                source_cwd=str(ws),
                target_workspace_path=str(ws),
                session_ids=["s-draft"],
                requested_mode="first_message_draft",
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=prev.preview_id,
                preview_checksum=prev.checksum,
                idempotency_key=f"idem-d-{suffix}-{uuid.uuid4().hex}",
                mode="first_message_draft",
            ),
            data_dir=settings.data_dir,
        )

    _run_worker(factory, settings.data_dir, registry, job.id)

    with factory() as session:
        ready = get_transfer(session, job.id, data_dir=settings.data_dir)
        assert ready.state == "draft_ready"
        target_sid = ready.items[0].target_session_id
        assert target_sid is not None
        return (
            settings,
            factory,
            registry,
            src_adapter,
            dst_adapter,
            job.id,
            ready.state_version,
            target_sid,
        )


def test_defect_d_send_draft_timeout_after_remote_delivery_reconciles_without_second_chat(
    tmp_path: Path,
) -> None:
    (
        settings,
        factory,
        registry,
        _src_adapter,
        dst_adapter,
        job_id,
        ver,
        known_target_sid,
    ) = _setup_draft_ready_job(tmp_path, "delivered-timeout")

    def _deliver_then_timeout(session_id: str, text: str) -> CatalogTurnResult:
        stored = dst_adapter.sessions[session_id]
        stored.turns_sent.append(text)
        stored.visible_in_listing = True
        stored.messages.append(_msg(0, "user", text))
        stored.messages.append(_msg(1, "assistant", "Remote reply succeeded"))
        stored.session.message_count = len(stored.messages)
        raise TimeoutError("Lost response after remote turn completed")

    dst_adapter.send_turn_handler = _deliver_then_timeout

    with factory() as session:
        with pytest.raises(CatalogTransportError):
            perform_transfer_action(
                session,
                job_id,
                action="send_draft",
                expected_version=ver,
                draft_text="Continue work from handoff\r\nPlease proceed.",
                registry=registry,
                data_dir=settings.data_dir,
            )

        after_err = get_transfer(session, job_id, data_dir=settings.data_dir)
        assert after_err.state == "needs_reconciliation"
        assert after_err.items[0].state == "needs_reconciliation"
        assert after_err.items[0].target_session_id == known_target_sid
        assert after_err.items[0].verification.get("reconcile_phase") == "draft_send"
        assert after_err.items[0].verification.get("draft_send_attempt_id")
        assert after_err.items[0].verification.get("draft_text_sha256")

        # Simulate reconnect losing in-memory creation markers
        dst_adapter.clear_markers()

        reconciled = perform_transfer_action(
            session,
            job_id,
            action="reconcile",
            expected_version=after_err.state_version,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert reconciled.state == "completed"
        assert reconciled.items[0].state == "verified"
        assert reconciled.items[0].verification_state == "passed"
        assert reconciled.items[0].target_session_id == known_target_sid
        assert reconciled.items[0].verification.get("draft_reconciled") is True

    # ZERO second chat, ZERO duplicate send_turn, ZERO find_by_marker calls!
    assert len(dst_adapter.sessions) == 1
    assert dst_adapter.send_turn_calls == 1
    assert dst_adapter.find_by_marker_calls == 0


def test_defect_d_send_draft_httpx_read_timeout_transitions_both_job_and_item(
    tmp_path: Path,
) -> None:
    (
        settings,
        factory,
        registry,
        _src_adapter,
        dst_adapter,
        job_id,
        ver,
        _known_target_sid,
    ) = _setup_draft_ready_job(tmp_path, "httpx-timeout")

    def _raise_httpx_timeout(_session_id: str, _text: str) -> CatalogTurnResult:
        raise httpx.ReadTimeout("timed out reading from opencode")

    dst_adapter.send_turn_handler = _raise_httpx_timeout

    with factory() as session:
        with pytest.raises(CatalogTransportError):
            perform_transfer_action(
                session,
                job_id,
                action="send_draft",
                expected_version=ver,
                draft_text="Send me",
                registry=registry,
                data_dir=settings.data_dir,
            )

        after = get_transfer(session, job_id, data_dir=settings.data_dir)
        assert after.state == "needs_reconciliation"
        assert after.items[0].state == "needs_reconciliation"


def test_defect_d_send_draft_non_completed_statuses_never_mark_verified(tmp_path: Path) -> None:
    # Sub-case 1: status="failed" -> item failed, job failed (NEVER verified!)
    (
        settings1,
        factory1,
        registry1,
        _src1,
        dst1,
        job_id1,
        ver1,
        _tid1,
    ) = _setup_draft_ready_job(tmp_path / "case1", "status-failed")

    dst1.send_turn_handler = lambda sid, _txt: CatalogTurnResult(
        turn_id="turn-fail-1", session_id=sid, status="failed"
    )

    with factory1() as session:
        res_fail = perform_transfer_action(
            session,
            job_id1,
            action="send_draft",
            expected_version=ver1,
            draft_text="Draft fail test",
            registry=registry1,
            data_dir=settings1.data_dir,
        )
        assert res_fail.state == "failed"
        assert res_fail.items[0].state == "failed"
        assert res_fail.items[0].verification_state == "failed"
        assert res_fail.items[0].error_code == "draft_turn_failed"

    # Sub-case 2: status="running" -> needs_reconciliation with draft_turn_id stored!
    (
        settings2,
        factory2,
        registry2,
        _src2,
        dst2,
        job_id2,
        ver2,
        _tid2,
    ) = _setup_draft_ready_job(tmp_path / "case2", "status-running")

    dst2.send_turn_handler = lambda sid, _txt: CatalogTurnResult(
        turn_id="turn-run-1", session_id=sid, status="running"
    )

    with factory2() as session:
        res_run = perform_transfer_action(
            session,
            job_id2,
            action="send_draft",
            expected_version=ver2,
            draft_text="Draft running test",
            registry=registry2,
            data_dir=settings2.data_dir,
        )
        assert res_run.state == "needs_reconciliation"
        assert res_run.items[0].state == "needs_reconciliation"
        assert res_run.items[0].verification.get("draft_turn_id") == "turn-run-1"


def test_defect_d_send_draft_failed_before_delivery_reconciles_back_to_draft_ready_same_session(
    tmp_path: Path,
) -> None:
    (
        settings,
        factory,
        registry,
        _src_adapter,
        dst_adapter,
        job_id,
        ver,
        known_target_sid,
    ) = _setup_draft_ready_job(tmp_path, "undelivered-timeout")

    def _timeout_before_delivery(_session_id: str, _text: str) -> CatalogTurnResult:
        raise TimeoutError("Connection reset before request reached model")

    dst_adapter.send_turn_handler = _timeout_before_delivery

    with factory() as session:
        with pytest.raises(CatalogTransportError):
            perform_transfer_action(
                session,
                job_id,
                action="send_draft",
                expected_version=ver,
                draft_text="Retryable draft text",
                registry=registry,
                data_dir=settings.data_dir,
            )

        after_err = get_transfer(session, job_id, data_dir=settings.data_dir)
        assert after_err.state == "needs_reconciliation"
        dst_adapter.clear_markers()

        reconciled = perform_transfer_action(
            session,
            job_id,
            action="reconcile",
            expected_version=after_err.state_version,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert reconciled.state == "draft_ready"
        assert reconciled.items[0].state == "draft_ready"
        assert reconciled.items[0].target_session_id == known_target_sid
        assert len(dst_adapter.sessions) == 1
        assert dst_adapter.find_by_marker_calls == 0

        # Now resend succeeds on the EXACT SAME target_session_id
        dst_adapter.send_turn_handler = None
        sent = perform_transfer_action(
            session,
            job_id,
            action="send_draft",
            expected_version=reconciled.state_version,
            draft_text="Retryable draft text",
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert sent.state == "completed"
        assert sent.items[0].state == "verified"
        assert sent.items[0].target_session_id == known_target_sid
        assert len(dst_adapter.sessions) == 1


# ---------------------------------------------------------------------------
# Defect E: source_project_id & Binding Validation in Shared Workspace
# ---------------------------------------------------------------------------


def test_defect_e_shared_folder_local_ide_id_resolves_preview_and_never_hides_binding(
    tmp_path: Path,
) -> None:
    settings, factory, ws = _make_env(tmp_path)
    ws_canonical = str(ws.resolve())
    oc_src_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-e-src"))
    oc_dst_adapter = _RecheckFakeCatalogAdapter("opencode", str(tmp_path / "oc-e-dst"))

    oc_src_adapter.seed_session(
        "oc-chat-1",
        title="OpenCode Chat 1",
        cwd=ws_canonical,
        project_id="oc-proj-99",
        messages=[_msg(0, "user", "Hi 1"), _msg(1, "assistant", "Hello 1")],
    )
    oc_src_adapter.seed_session(
        "oc-chat-2",
        title="OpenCode Chat 2",
        cwd=ws_canonical,
        project_id="oc-proj-99",
        messages=[_msg(0, "user", "Hi 2"), _msg(1, "assistant", "Hello 2")],
    )

    with factory() as session:
        src_prof = _seed_profile(
            session, name="OC Src", kind="opencode", transfer_caps=_caps_with_guard()
        )
        dst_prof = _seed_profile(
            session, name="OC Dst", kind="opencode", transfer_caps=_caps_with_guard()
        )

        # Local IDE project sharing the exact same folder
        ide_proj = Project(
            id="ide-proj-1",
            name="Shared Folder Project",
            workspace_entered_path=ws_canonical,
            workspace_normalized_path=ws_canonical,
            workspace_identity_dev=101,
            workspace_identity_ino=202,
            created_at=time.time(),
            updated_at=time.time(),
        )
        session.add(ide_proj)
        session.flush()

        oc_binding = HarnessProjectBinding(
            id="bind-oc-99",
            source_kind="opencode",
            harness_profile_id=src_prof.id,
            store_id=oc_src_adapter.store_id(),
            external_project_id="oc-proj-99",
            name="Shared Folder Project",
            canonical_path=ws_canonical,
            roots_json=json.dumps([ws_canonical]),
            local_project_id="ide-proj-1",
            binding_status="active",
            created_at=time.time(),
            updated_at=time.time(),
        )
        session.add(oc_binding)
        session.commit()

    registry = CatalogAdapterRegistry()
    registry.register_override(src_prof.id, oc_src_adapter)
    registry.register_override(dst_prof.id, oc_dst_adapter)

    with factory() as session:
        # 1. Preview with mistaken local IDE ID resolves to binding's external_project_id
        #    and lists BOTH chats!
        prev_from_local_id = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_project_id="ide-proj-1",
                source_cwd=ws_canonical,
                target_workspace_path=ws_canonical,
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert {it.source_session_id for it in prev_from_local_id.items} == {
            "oc-chat-1",
            "oc-chat-2",
        }

        # 2. Preview with authoritative external project ID also lists BOTH chats
        prev_from_ext_id = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_project_id="oc-proj-99",
                source_cwd=ws_canonical,
                target_workspace_path=ws_canonical,
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert {it.source_session_id for it in prev_from_ext_id.items} == {
            "oc-chat-1",
            "oc-chat-2",
        }

        # 3. Attempting empty-binding move while 2 active chats exist NEVER hides the binding!
        empty_prev = preview_transfer(
            session,
            TransferPreviewRequest(
                operation="move_project",
                source_kind="opencode",
                source_profile_id=src_prof.id,
                target_kind="opencode",
                target_profile_id=dst_prof.id,
                source_project_id="ide-proj-1",
                source_cwd=ws_canonical,
                target_workspace_path=ws_canonical,
                session_ids=[],
            ),
            registry=registry,
            data_dir=settings.data_dir,
        )
        empty_job = create_transfer(
            session,
            TransferCreateRequest(
                preview_id=empty_prev.preview_id,
                preview_checksum=empty_prev.checksum,
                idempotency_key=f"idem-e-empty-{uuid.uuid4().hex}",
                mode="full_import",
                confirm_empty_binding_only=True,
            ),
            data_dir=settings.data_dir,
        )

    _run_worker(factory, settings.data_dir, registry, empty_job.id)

    with factory() as session:
        ready = get_transfer(session, empty_job.id, data_dir=settings.data_dir)
        assert ready.state == "awaiting_archive_confirmation"
        done = perform_transfer_action(
            session,
            empty_job.id,
            action="confirm_archive",
            expected_version=ready.state_version,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert done.source_binding_hidden is False
        binding_after = session.get(HarnessProjectBinding, "bind-oc-99")
        assert binding_after is not None
        assert binding_after.binding_status == "active"

        # 4. Defense-in-depth: if a job explicitly carries mismatched local IDE project_id
        #    in options_json, _action_confirm_archive FORBIDS hiding with
        #    binding_project_id_mismatch even when 0 chats remain!
        oc_src_adapter.sessions.clear()
        mismatch_job_id = uuid.uuid4().hex
        now = time.time()
        mismatch_job = TransferJob(
            id=mismatch_job_id,
            operation="move_project",
            mode="full_import",
            format_version="TranscriptV1",
            idempotency_key=f"idem-e-mismatch-{uuid.uuid4().hex}",
            request_hash="a" * 64,
            preview_id="prev-synthetic",
            preview_checksum="b" * 64,
            source_kind="opencode",
            source_profile_id=src_prof.id,
            source_store_id=oc_src_adapter.store_id(),
            target_kind="opencode",
            target_profile_id=dst_prof.id,
            target_store_id=oc_dst_adapter.store_id(),
            source_workspace_path=ws_canonical,
            target_workspace_path=ws_canonical,
            source_binding_id="bind-oc-99",
            source_binding_hidden=False,
            options_json=json.dumps({"source_project_id": "ide-proj-1"}),
            state="awaiting_archive_confirmation",
            state_version=1,
            created_at=now,
            updated_at=now,
        )
        session.add(mismatch_job)
        session.commit()

        mismatch_done = perform_transfer_action(
            session,
            mismatch_job_id,
            action="confirm_archive",
            expected_version=1,
            registry=registry,
            data_dir=settings.data_dir,
        )
        assert mismatch_done.source_binding_hidden is False
        assert "binding_project_id_mismatch" in mismatch_done.summary.get("warnings", [])
        binding_still_active = session.get(HarnessProjectBinding, "bind-oc-99")
        assert binding_still_active is not None
        assert binding_still_active.binding_status == "active"
