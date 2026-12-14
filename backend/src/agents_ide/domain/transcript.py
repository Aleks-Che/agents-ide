"""TranscriptV1 model, secret scanner, redaction, context handoff, and verification."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal

from pydantic import BaseModel, Field

SourceKind = Literal["ide", "codex", "opencode", "antigravity"]
SessionKind = Literal["main", "branch", "service"]
MessageRole = Literal["user", "assistant", "system", "note"]
PartType = Literal["text", "code", "attachment", "tool_excerpt"]
LossSeverity = Literal["info", "warning", "blocking"]


class TranscriptPart(BaseModel):
    type: PartType
    text: str | None = None
    language: str | None = None
    filename: str | None = None
    mime_type: str | None = None
    byte_size: int | None = None
    available: bool = True
    source_ref: str | None = None
    tool_name: str | None = None


class TranscriptMessage(BaseModel):
    ordinal: int
    external_id: str | None = None
    role: MessageRole
    created_at: float | None = None
    parts: list[TranscriptPart] = Field(default_factory=list)


class TranscriptLoss(BaseModel):
    code: str
    severity: LossSeverity
    message: str
    message_ordinal: int | None = None
    count: int = 1


class TranscriptExcluded(BaseModel):
    kind: str
    count: int
    description: str


class SecretFinding(BaseModel):
    finding_id: str
    message_ordinal: int
    part_index: int
    start: int
    end: int
    kind: str
    masked_preview: str


class TranscriptRedaction(BaseModel):
    message_ordinal: int
    part_index: int
    replacement_text: str = "[REDACTED]"
    finding_id: str | None = None
    start: int | None = None
    end: int | None = None


class TranscriptV1(BaseModel):
    schema_version: Literal["TranscriptV1"] = "TranscriptV1"
    source_kind: SourceKind
    store_id: str
    source_profile_id: str | None = None
    external_project_id: str | None = None
    external_session_id: str
    parent_session_id: str | None = None
    session_kind: SessionKind = "main"
    cwd: str | None = None
    title: str
    created_at: float | None = None
    updated_at: float | None = None
    messages: list[TranscriptMessage] = Field(default_factory=list)
    excluded: list[TranscriptExcluded] = Field(default_factory=list)
    losses: list[TranscriptLoss] = Field(default_factory=list)
    fingerprint_sha256: str = ""


def normalize_text(text: str) -> str:
    """Normalize transport line endings (CRLF / CR) to LF."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalized_language(language: str | None) -> str | None:
    if language is None:
        return None
    stripped = language.strip().lower()
    return stripped or None


def _canonical_part_payload(part: TranscriptPart) -> dict[str, Any]:
    return {
        "type": part.type,
        "text": normalize_text(part.text) if part.text is not None else None,
        "language": _normalized_language(part.language),
        "filename": part.filename,
        "mime_type": part.mime_type,
        "byte_size": part.byte_size,
        "available": part.available,
        "tool_name": part.tool_name,
    }


def compute_message_fingerprint(msg: TranscriptMessage) -> str:
    """Compute a deterministic SHA-256 fingerprint for a single message's role and parts."""
    payload = {
        "role": msg.role,
        "parts": [_canonical_part_payload(part) for part in msg.parts],
    }
    return _sha256_text(_canonical_json(payload))


def compute_transcript_fingerprint(
    transcript: TranscriptV1,
    *,
    child_session_ids: Sequence[str] = (),
    filter_options: Mapping[str, Any] | None = None,
    target_binding: Mapping[str, Any] | None = None,
) -> str:
    """Compute a SHA-256 fingerprint covering history, relations, filters, and target binding."""
    payload: dict[str, Any] = {
        "schema_version": transcript.schema_version,
        "source_kind": transcript.source_kind,
        "store_id": transcript.store_id,
        "external_project_id": transcript.external_project_id,
        "external_session_id": transcript.external_session_id,
        "parent_session_id": transcript.parent_session_id,
        "session_kind": transcript.session_kind,
        "cwd": transcript.cwd,
        "title": normalize_text(transcript.title),
        "messages": [
            {
                "ordinal": msg.ordinal,
                "fingerprint": compute_message_fingerprint(msg),
            }
            for msg in transcript.messages
        ],
        "excluded": [
            {"kind": item.kind, "count": item.count}
            for item in sorted(
                transcript.excluded, key=lambda item: (item.kind, item.count, item.description)
            )
        ],
        "child_session_ids": sorted(set(child_session_ids)),
        "filter_options": dict(filter_options) if filter_options is not None else {},
        "target_binding": dict(target_binding) if target_binding is not None else {},
    }
    return _sha256_text(_canonical_json(payload))


_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str], int], ...] = (
    (
        "pem_private_key",
        re.compile(
            r"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
            r"[\s\S]*?"
            r"-----END (?:[A-Z0-9 ]+ )?PRIVATE KEY-----"
        ),
        0,
    ),
    (
        "openai_api_key",
        re.compile(r"\b(sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,})\b"),
        1,
    ),
    (
        "github_token",
        re.compile(r"\b((?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b"),
        1,
    ),
    (
        "aws_access_key",
        re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"),
        1,
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{12,})"),
        1,
    ),
    (
        "secret_assignment",
        re.compile(
            r"(?i)\b(?:api[_-]?key|password|passwd|pwd|secret|access[_-]?token|"
            r"refresh[_-]?token|auth[_-]?token|token)\s*[:=]\s*[\"']?([^\s\"';,}{\[\]]{6,})[\"']?"
        ),
        1,
    ),
)

_REDACTED_MARKERS = frozenset({"[redacted]", "redacted", "****"})


def _mask_secret(raw: str, kind: str) -> str:
    """Produce a safe masked preview without ever exposing the raw secret."""
    if kind == "pem_private_key":
        return "-----BEGIN PRIVATE KEY----- [REDACTED]"
    if len(raw) <= 8:
        return "****"
    if kind in {"openai_api_key", "github_token", "aws_access_key"}:
        prefix = (
            "sk-"
            if raw.startswith("sk-")
            else "github_pat_"
            if raw.startswith("github_pat_")
            else raw[:4]
        )
        if len(raw) >= len(prefix) + 8:
            return f"{prefix}****...{raw[-4:]}"
        return f"{prefix}****"
    if len(raw) >= 10:
        return f"****...{raw[-4:]}"
    return "****"


def _finding_id(
    message_ordinal: int,
    part_index: int,
    kind: str,
    secret_hash: str,
    occurrence: int,
) -> str:
    return _sha256_text(f"{message_ordinal}:{part_index}:{kind}:{secret_hash}:{occurrence}")[:16]


def scan_secrets(transcript: TranscriptV1) -> list[SecretFinding]:
    """Scan transcript text/code/tool parts for potential secrets without logging raw values."""
    findings: list[SecretFinding] = []
    for msg in transcript.messages:
        for part_index, part in enumerate(msg.parts):
            if not part.text:
                continue
            text = part.text
            occupied: list[tuple[int, int]] = []
            raw_matches: list[tuple[int, int, str, str]] = []
            for kind, pattern, group_idx in _SECRET_PATTERNS:
                for match in pattern.finditer(text):
                    start, end = match.span(group_idx)
                    if start >= end:
                        continue
                    raw = text[start:end]
                    if raw.strip().lower() in _REDACTED_MARKERS:
                        continue
                    if any(start < occ_end and end > occ_start for occ_start, occ_end in occupied):
                        continue
                    occupied.append((start, end))
                    raw_matches.append((start, end, kind, raw))
            raw_matches.sort(key=lambda item: (item[0], item[1]))
            occ_counts: dict[tuple[str, str], int] = {}
            for start, end, kind, raw in raw_matches:
                secret_hash = _sha256_text(raw)[:24]
                occ_key = (kind, secret_hash)
                occ = occ_counts.get(occ_key, 0)
                occ_counts[occ_key] = occ + 1
                findings.append(
                    SecretFinding(
                        finding_id=_finding_id(msg.ordinal, part_index, kind, secret_hash, occ),
                        message_ordinal=msg.ordinal,
                        part_index=part_index,
                        start=start,
                        end=end,
                        kind=kind,
                        masked_preview=_mask_secret(raw, kind),
                    )
                )
    findings.sort(key=lambda f: (f.message_ordinal, f.part_index, f.start, f.end))
    return findings


def apply_redactions_detailed(
    transcript: TranscriptV1,
    redactions: Sequence[TranscriptRedaction],
    *,
    redact_finding_ids: Sequence[str] = (),
    strict: bool = False,
) -> tuple[TranscriptV1, list[str], list[str]]:
    """Apply redactions to an unchanged snapshot and report applied vs unapplied finding IDs."""
    dedup_finding_ids = list(dict.fromkeys(redact_finding_ids))
    need_findings = bool(dedup_finding_ids) or any(
        item.finding_id is not None and item.start is None and item.end is None
        for item in redactions
    )
    findings_by_id: dict[str, SecretFinding] = (
        {finding.finding_id: finding for finding in scan_secrets(transcript)}
        if need_findings
        else {}
    )

    full_replacements: dict[tuple[int, int], str] = {}
    # Tuple format: (start, end, replacement_text, priority) where custom=1 > default=0.
    span_replacements: dict[tuple[int, int], list[tuple[int, int, str, int]]] = {}
    applied_finding_ids: list[str] = []
    unapplied_finding_ids: list[str] = []
    seen_applied: set[str] = set()
    seen_unapplied: set[str] = set()

    def _record_applied(fid: str) -> None:
        if fid not in seen_applied:
            seen_applied.add(fid)
            applied_finding_ids.append(fid)

    def _record_unapplied(fid: str) -> None:
        if fid not in seen_unapplied:
            seen_unapplied.add(fid)
            unapplied_finding_ids.append(fid)

    for finding_id in dedup_finding_ids:
        finding = findings_by_id.get(finding_id)
        if finding is None:
            _record_unapplied(finding_id)
            continue
        _record_applied(finding_id)
        key = (finding.message_ordinal, finding.part_index)
        span_replacements.setdefault(key, []).append((finding.start, finding.end, "[REDACTED]", 0))

    for item in redactions:
        key = (item.message_ordinal, item.part_index)
        if item.start is not None and item.end is not None:
            span_replacements.setdefault(key, []).append(
                (item.start, item.end, item.replacement_text, 1)
            )
            if item.finding_id is not None and item.finding_id in findings_by_id:
                _record_applied(item.finding_id)
        elif item.finding_id is not None:
            finding = findings_by_id.get(item.finding_id)
            if finding is None:
                _record_unapplied(item.finding_id)
                continue
            _record_applied(item.finding_id)
            f_key = (finding.message_ordinal, finding.part_index)
            span_replacements.setdefault(f_key, []).append(
                (finding.start, finding.end, item.replacement_text, 1)
            )
        else:
            full_replacements[key] = item.replacement_text

    if strict and unapplied_finding_ids:
        raise ValueError(f"Unapplied secret finding IDs: {', '.join(unapplied_finding_ids)}")

    applied_count = 0
    new_messages: list[TranscriptMessage] = []
    for msg in transcript.messages:
        new_parts: list[TranscriptPart] = []
        for part_index, part in enumerate(msg.parts):
            key = (msg.ordinal, part_index)
            if key in full_replacements:
                new_parts.append(part.model_copy(update={"text": full_replacements[key]}))
                applied_count += 1
                continue
            spans = span_replacements.get(key)
            if spans and part.text is not None:
                text = part.text
                text_len = len(text)
                clamped = sorted(
                    (
                        (
                            max(0, min(start, text_len)),
                            max(0, min(end, text_len)),
                            replacement,
                            priority,
                        )
                        for start, end, replacement, priority in spans
                        if start < end
                    ),
                    key=lambda s: (s[0], s[1], -s[3]),
                )
                merged: list[tuple[int, int, str, int]] = []
                for start, end, replacement, priority in clamped:
                    if merged and start < merged[-1][1]:
                        prev_start, prev_end, prev_rep, prev_prio = merged[-1]
                        chosen_rep = replacement if priority > prev_prio else prev_rep
                        chosen_prio = max(priority, prev_prio)
                        merged[-1] = (prev_start, max(prev_end, end), chosen_rep, chosen_prio)
                    else:
                        merged.append((start, end, replacement, priority))
                for start, end, replacement, _ in reversed(merged):
                    text = text[:start] + replacement + text[end:]
                    applied_count += 1
                new_parts.append(part.model_copy(update={"text": text}))
            else:
                new_parts.append(part.model_copy(deep=True))
        new_messages.append(msg.model_copy(update={"parts": new_parts}))

    new_losses = [loss.model_copy(deep=True) for loss in transcript.losses]
    if applied_count > 0:
        new_losses.append(
            TranscriptLoss(
                code="content_redacted",
                severity="info",
                message=f"Redacted {applied_count} sensitive segment(s) before transfer.",
                count=applied_count,
            )
        )

    updated = transcript.model_copy(
        update={
            "messages": new_messages,
            "losses": new_losses,
        },
        deep=True,
    )
    redacted_transcript = updated.model_copy(
        update={"fingerprint_sha256": compute_transcript_fingerprint(updated)}
    )
    return redacted_transcript, applied_finding_ids, unapplied_finding_ids


def apply_redactions(
    transcript: TranscriptV1,
    redactions: Sequence[TranscriptRedaction],
    *,
    redact_finding_ids: Sequence[str] = (),
    strict: bool = False,
) -> TranscriptV1:
    """Return a redacted copy of TranscriptV1 with an info loss entry and updated fingerprint."""
    redacted, _, _ = apply_redactions_detailed(
        transcript,
        redactions,
        redact_finding_ids=redact_finding_ids,
        strict=strict,
    )
    return redacted


def _render_part_for_handoff(
    part: TranscriptPart,
    *,
    include_tool_excerpts: bool,
    include_attachments_meta: bool,
) -> tuple[str | None, bool, bool, bool]:
    """Return (rendered_text, omitted_tool, omitted_attachment, unavailable_attachment)."""
    if part.type == "text":
        text = normalize_text(part.text or "").strip()
        return (text if text else None), False, False, False
    if part.type == "code":
        lang = part.language.strip() if part.language else ""
        code = normalize_text(part.text or "")
        return f"```{lang}\n{code}\n```", False, False, False
    if part.type == "attachment":
        if not include_attachments_meta:
            return None, False, True, False
        status = "available" if part.available else "unavailable"
        name = part.filename or "unnamed"
        mime = part.mime_type or "application/octet-stream"
        size = f"{part.byte_size} bytes" if part.byte_size is not None else "unknown size"
        return f"[Attachment: {name} ({mime}, {size}, {status})]", False, False, not part.available
    if part.type == "tool_excerpt":
        if not include_tool_excerpts:
            return None, True, False, False
        tool = part.tool_name or "tool"
        body = normalize_text(part.text or "").strip()
        return f"[Tool excerpt ({tool})]: {body}", False, False, False
    return None, False, False, False


def _raw_history_char_count(messages: Sequence[TranscriptMessage]) -> int:
    total = 0
    for msg in messages:
        for part in msg.parts:
            if part.text:
                total += len(normalize_text(part.text))
    return total


def _truncate_block(text: str, limit: int) -> str:
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    suffix = "\n...[truncated]"
    if limit <= len(suffix):
        return text[:limit]
    return text[: limit - len(suffix)].rstrip() + suffix


def _extract_open_points(messages: Sequence[TranscriptMessage]) -> list[str]:
    points: list[str] = []
    seen: set[str] = set()
    # Inspect up to the last 4 messages for explicit questions or unresolved requests.
    for msg in messages[-4:]:
        for part in msg.parts:
            if part.type != "text" or not part.text:
                continue
            for raw_line in normalize_text(part.text).splitlines():
                line = raw_line.strip()
                if not line:
                    continue
                if line.endswith("?") or line.lower().startswith(
                    ("todo:", "open:", "next:", "question:")
                ):
                    clipped = line if len(line) <= 240 else line[:237] + "..."
                    if clipped not in seen:
                        seen.add(clipped)
                        points.append(f"- [{msg.role} #{msg.ordinal}] {clipped}")
                if len(points) >= 6:
                    return points
    if not points and messages:
        last = messages[-1]
        for part in last.parts:
            if part.type == "text" and part.text:
                summary = normalize_text(part.text).strip().splitlines()[0].strip()
                if summary:
                    clipped = summary if len(summary) <= 240 else summary[:237] + "..."
                    points.append(f"- Latest ({last.role} #{last.ordinal}): {clipped}")
                    break
    return points


def build_context_handoff_package(
    transcript: TranscriptV1,
    *,
    max_chars: int = 24000,
    selected_ordinals: Sequence[int] | None = None,
    include_tool_excerpts: bool = False,
    include_attachments_meta: bool = True,
    provenance_note: str | None = None,
) -> tuple[str, list[TranscriptLoss], bool]:
    """Deterministically build a structured context handoff package without calling any LLM.

    Separates full saved history size from first-turn context size, structures Task,
    Key Excerpts, Code Blocks, and Open Points, and explicitly reports any truncation or
    omission in the returned losses list.
    """
    losses: list[TranscriptLoss] = [loss.model_copy(deep=True) for loss in transcript.losses]
    full_message_count = len(transcript.messages)
    full_history_chars = _raw_history_char_count(transcript.messages)

    if selected_ordinals is not None:
        selected_set = set(selected_ordinals)
        messages = [msg for msg in transcript.messages if msg.ordinal in selected_set]
        filtered_out = full_message_count - len(messages)
        if filtered_out > 0:
            losses.append(
                TranscriptLoss(
                    code="messages_filtered",
                    severity="info",
                    message=(
                        f"Selected {len(messages)} of {full_message_count} messages "
                        f"({filtered_out} excluded by selection)."
                    ),
                    count=filtered_out,
                )
            )
    else:
        messages = list(transcript.messages)

    omitted_tools = 0
    omitted_attachments = 0
    unavailable_attachments = 0
    rendered_entries: list[tuple[int, str]] = []
    code_blocks: list[tuple[int, str, str]] = []

    for msg in messages:
        rendered_parts: list[str] = []
        for part in msg.parts:
            rendered, is_omitted_tool, is_omitted_att, is_unavail_att = _render_part_for_handoff(
                part,
                include_tool_excerpts=include_tool_excerpts,
                include_attachments_meta=include_attachments_meta,
            )
            if is_omitted_tool:
                omitted_tools += 1
            if is_omitted_att:
                omitted_attachments += 1
            if is_unavail_att:
                unavailable_attachments += 1
            if rendered is not None:
                rendered_parts.append(rendered)
            if part.type == "code" and part.text is not None:
                lang = part.language.strip() if part.language else "text"
                code_blocks.append((msg.ordinal, lang, normalize_text(part.text)))
        if rendered_parts:
            body = "\n\n".join(rendered_parts)
            rendered_entries.append((msg.ordinal, f"### [{msg.ordinal}] {msg.role}\n{body}"))

    if omitted_tools > 0:
        losses.append(
            TranscriptLoss(
                code="tool_excerpts_omitted",
                severity="info",
                message=f"Omitted {omitted_tools} tool excerpt(s) from context handoff.",
                count=omitted_tools,
            )
        )
    if omitted_attachments > 0:
        losses.append(
            TranscriptLoss(
                code="attachments_omitted",
                severity="info",
                message=(
                    f"Omitted {omitted_attachments} attachment reference(s) from context handoff."
                ),
                count=omitted_attachments,
            )
        )
    if unavailable_attachments > 0:
        losses.append(
            TranscriptLoss(
                code="unavailable_attachments",
                severity="warning",
                message=(
                    f"{unavailable_attachments} attachment(s) referenced in the conversation "
                    "are unavailable locally."
                ),
                count=unavailable_attachments,
            )
        )

    header_lines = [
        f"# Context Handoff: {normalize_text(transcript.title)}",
        f"- Source: {transcript.source_kind} / session `{transcript.external_session_id}`",
        f"- Full saved history: {full_message_count} message(s), {full_history_chars} char(s)",
        f"- First-turn context budget: {max_chars} char(s)",
    ]
    if transcript.cwd:
        header_lines.append(f"- Workspace: `{transcript.cwd}`")
    if provenance_note:
        header_lines.append(f"- Provenance: {normalize_text(provenance_note)}")
    header_section = "\n".join(header_lines)

    first_user_text = ""
    for msg in messages:
        if msg.role == "user":
            text_chunks = [
                normalize_text(part.text).strip()
                for part in msg.parts
                if part.type == "text" and part.text and part.text.strip()
            ]
            if text_chunks:
                first_user_text = "\n\n".join(text_chunks)
                break
    task_body = (
        _truncate_block(first_user_text, min(1500, max(200, max_chars // 4)))
        if first_user_text
        else "(No initial user task recorded.)"
    )
    task_section = f"## Task\n{task_body}"

    open_points = _extract_open_points(messages)
    open_points_body = "\n".join(open_points) if open_points else "(No explicit open points.)"
    open_points_section = f"## Open Points\n{open_points_body}"

    def _assemble(excerpts_body: str, code_section_body: str) -> str:
        sections = [
            header_section,
            task_section,
            f"## Key Excerpts\n{excerpts_body}",
        ]
        if code_section_body:
            sections.append(f"## Code Blocks\n{code_section_body}")
        sections.append(open_points_section)
        return "\n\n".join(sections)

    if code_blocks:
        code_index_lines = [
            f"- Message #{ordinal} ({lang}, {len(code)} chars)"
            for ordinal, lang, code in code_blocks
        ]
        full_code_section = "\n".join(code_index_lines)
    else:
        full_code_section = ""

    full_excerpts_body = (
        "\n\n".join(entry for _, entry in rendered_entries)
        if rendered_entries
        else "(No messages in source conversation.)"
    )
    full_document = _assemble(full_excerpts_body, full_code_section)

    if max_chars <= 0:
        losses.append(
            TranscriptLoss(
                code="context_truncated",
                severity="warning",
                message="Context handoff budget is zero; all content truncated.",
                count=max(1, len(rendered_entries)),
            )
        )
        return "", losses, True

    if len(full_document) <= max_chars:
        return full_document, losses, False

    # Deterministic budget-constrained selection: keep head + tail excerpts so both initial
    # context and most recent turns survive, and preserve omitted code blocks if space allows.
    fixed_shell = _assemble("", "")
    available_for_body = max_chars - len(fixed_shell) - 160

    truncated = True
    omitted_count = 0

    if available_for_body <= 0 or not rendered_entries:
        omitted_count = len(rendered_entries)
        result = _truncate_block(full_document, max_chars)
    else:
        head_entries: list[tuple[int, str]] = []
        tail_entries: list[tuple[int, str]] = []
        used = 0

        # Prioritize most recent turns (tail), while keeping the earliest turn if possible.
        if len(rendered_entries) >= 1:
            first_ord, first_text = rendered_entries[0]
            head_cap = min(len(first_text), max(120, available_for_body // 4))
            clipped_first = _truncate_block(first_text, head_cap)
            head_entries.append((first_ord, clipped_first))
            used += len(clipped_first) + 2

        remaining_entries = rendered_entries[1:]
        for ordinal, entry in reversed(remaining_entries):
            needed = len(entry) + 2
            if used + needed <= available_for_body:
                tail_entries.append((ordinal, entry))
                used += needed
            elif not tail_entries and available_for_body - used >= 80:
                clipped = _truncate_block(entry, available_for_body - used - 2)
                tail_entries.append((ordinal, clipped))
                used += len(clipped) + 2
                break
            else:
                break
        tail_entries.reverse()

        kept_ordinals = {ord_ for ord_, _ in head_entries} | {ord_ for ord_, _ in tail_entries}
        omitted_count = len(rendered_entries) - len(kept_ordinals)
        parts_out = [text for _, text in head_entries]
        if omitted_count > 0:
            parts_out.append(
                f"[... omitted {omitted_count} message(s) due to "
                f"{max_chars}-char context budget ...]"
            )
        parts_out.extend(text for _, text in tail_entries)
        excerpts_body = "\n\n".join(parts_out)

        # Include a compact code block summary if it fits within remaining budget.
        code_summary = ""
        if code_blocks:
            omitted_code_blocks = [cb for cb in code_blocks if cb[0] not in kept_ordinals]
            summary_lines = [
                f"- Message #{ordinal} ({lang}, {len(code)} chars)"
                + (" [omitted from excerpts]" if ordinal not in kept_ordinals else "")
                for ordinal, lang, code in code_blocks[:20]
            ]
            if len(code_blocks) > 20:
                summary_lines.append(f"- ... and {len(code_blocks) - 20} more code block(s)")
            if omitted_code_blocks:
                summary_lines.append(
                    f"({len(omitted_code_blocks)} code block(s) reside in omitted middle turns "
                    "and remain in full saved history.)"
                )
            candidate_code_summary = "\n".join(summary_lines)
            if len(_assemble(excerpts_body, candidate_code_summary)) <= max_chars:
                code_summary = candidate_code_summary

        result = _assemble(excerpts_body, code_summary)
        if len(result) > max_chars:
            result = _truncate_block(result, max_chars)

    losses.append(
        TranscriptLoss(
            code="context_truncated",
            severity="warning",
            message=(
                f"Context handoff truncated to {max_chars} chars "
                f"(full history: {full_history_chars} chars across {full_message_count} messages; "
                f"{omitted_count} message(s) omitted)."
            ),
            count=max(1, omitted_count),
        )
    )
    return result, losses, truncated


def verify_message_sequence(
    expected: Sequence[TranscriptMessage],
    actual: Sequence[TranscriptMessage],
) -> tuple[bool, list[str]]:
    """Verify ordered message count, roles, normalized text/code, and supported attachments."""
    mismatches: list[str] = []
    if len(expected) != len(actual):
        mismatches.append(f"message_count_mismatch: expected={len(expected)}, actual={len(actual)}")

    for idx in range(min(len(expected), len(actual))):
        exp = expected[idx]
        act = actual[idx]
        if exp.role != act.role:
            mismatches.append(
                f"message[{idx}].role_mismatch: expected={exp.role}, actual={act.role}"
            )
        if compute_message_fingerprint(exp) == compute_message_fingerprint(act):
            continue

        if len(exp.parts) != len(act.parts):
            mismatches.append(
                f"message[{idx}].part_count_mismatch: "
                f"expected={len(exp.parts)}, actual={len(act.parts)}"
            )
            continue

        for p_idx, (ep, ap) in enumerate(zip(exp.parts, act.parts, strict=True)):
            if ep.type != ap.type:
                mismatches.append(
                    f"message[{idx}].part[{p_idx}].type_mismatch: "
                    f"expected={ep.type}, actual={ap.type}"
                )
                continue
            if ep.type in ("text", "code", "tool_excerpt"):
                exp_norm = normalize_text(ep.text or "")
                act_norm = normalize_text(ap.text or "")
                if exp_norm != act_norm:
                    mismatches.append(
                        f"message[{idx}].part[{p_idx}].text_mismatch: "
                        f"expected_sha256={_sha256_text(exp_norm)[:12]}({len(exp_norm)}c), "
                        f"actual_sha256={_sha256_text(act_norm)[:12]}({len(act_norm)}c)"
                    )
                if ep.type == "code" and _normalized_language(ep.language) != _normalized_language(
                    ap.language
                ):
                    mismatches.append(
                        f"message[{idx}].part[{p_idx}].language_mismatch: "
                        f"expected={_normalized_language(ep.language)}, "
                        f"actual={_normalized_language(ap.language)}"
                    )
                if ep.type == "tool_excerpt" and ep.tool_name != ap.tool_name:
                    mismatches.append(
                        f"message[{idx}].part[{p_idx}].tool_name_mismatch: "
                        f"expected={ep.tool_name}, actual={ap.tool_name}"
                    )
            elif ep.type == "attachment":
                exp_meta = (ep.filename, ep.mime_type, ep.byte_size, ep.available)
                act_meta = (ap.filename, ap.mime_type, ap.byte_size, ap.available)
                if exp_meta != act_meta:
                    mismatches.append(
                        f"message[{idx}].part[{p_idx}].attachment_mismatch: "
                        f"expected={exp_meta}, actual={act_meta}"
                    )

    return len(mismatches) == 0, mismatches


__all__ = [
    "LossSeverity",
    "MessageRole",
    "PartType",
    "SecretFinding",
    "SessionKind",
    "SourceKind",
    "TranscriptExcluded",
    "TranscriptLoss",
    "TranscriptMessage",
    "TranscriptPart",
    "TranscriptRedaction",
    "TranscriptV1",
    "apply_redactions",
    "apply_redactions_detailed",
    "build_context_handoff_package",
    "compute_message_fingerprint",
    "compute_transcript_fingerprint",
    "normalize_text",
    "scan_secrets",
    "verify_message_sequence",
]
