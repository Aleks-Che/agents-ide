"""Review the run workspace against its starting commit and deliver explicit feedback."""

from __future__ import annotations

import difflib
import hashlib
import json
import time
from collections.abc import Iterator
from itertools import islice
from pathlib import Path
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from agents_ide.domain.common import content_hash, to_json
from agents_ide.domain.schemas import ApiModel, ApiOutput
from agents_ide.domain.workspace import collect_workspace, workspace_scope
from agents_ide.engine.artifacts import ArtifactPayload, record_artifact, sanitize
from agents_ide.engine.git_commit import is_path_allowed
from agents_ide.engine.git_process import GitTransport, run_git, using_transport
from agents_ide.engine.run_configuration import effective_snapshot
from agents_ide.engine.worktrees import effective_workspace
from agents_ide.errors import AppError
from agents_ide.persistence.models import Run, RunReviewDraft, StepExecution
from agents_ide.security.workspace_read import read_workspace_file
from agents_ide.services.git_changes import _sensitive
from agents_ide.services.mapping import get_or_404
from agents_ide.services.transactions import begin_write

FILE_LIMIT = 64 * 1024
ROW_LIMIT = 300


class ReviewLine(ApiOutput):
    anchor: str
    change: Literal["added", "removed", "context"]
    text: str


class ReviewFile(ApiOutput):
    path: str
    fingerprint: str
    lines: list[ReviewLine]
    truncated: bool


class ReviewNote(ApiModel):
    path: str = Field(min_length=1, max_length=1024)
    fingerprint: str = Field(pattern=r"^[a-f0-9]{64}$")
    anchor: str | None = Field(default=None, pattern=r"^(old|new):[1-9][0-9]{0,8}$")
    text: str = Field(min_length=1, max_length=1500)


class SaveReviewDraft(ApiModel):
    revision: int = Field(ge=0)
    notes: list[ReviewNote] = Field(max_length=16)


class ReviewDraft(ApiOutput):
    revision: int
    notes: list[ReviewNote]
    submitted_command: str | None


class ReviewTarget(ApiOutput):
    node_id: str
    execution_id: str
    label: str


class WorkspaceReview(ApiOutput):
    base: str
    files: list[str]
    file: ReviewFile | None
    draft: ReviewDraft
    targets: list[ReviewTarget]


def _targets(session: Session, run: Run) -> list[ReviewTarget]:
    from agents_ide.services.stage_restart import STOPPED_STATES, restart_blocked_reason

    if run.state not in STOPPED_STATES:
        return []
    runtime = json.loads(run.runtime_json)
    graph = {node["id"]: node for node in effective_snapshot(run)["graph"]["nodes"]}
    visited: set[str] = set()
    targets = []
    for execution in session.scalars(
        select(StepExecution)
        .where(StepExecution.run_id == run.id)
        .order_by(StepExecution.started_at.desc(), StepExecution.visit_index.desc())
    ):
        node = graph.get(execution.node_id, {})
        if node.get("type") in {"GitCommit", "PlanControl"}:
            break
        if execution.node_id in visited:
            continue
        visited.add(execution.node_id)
        if (
            node.get("type") == "AgentTask"
            and node.get("config", {}).get("role") != "verifier"
            and not restart_blocked_reason(session, run, runtime, "AgentTask", execution)
        ):
            targets.append(
                ReviewTarget(
                    node_id=execution.node_id,
                    execution_id=execution.id,
                    label=node.get("label") or execution.node_id,
                )
            )
    return targets


def _draft(row: RunReviewDraft | None) -> ReviewDraft:
    return ReviewDraft(
        revision=row.revision if row else 0,
        notes=json.loads(row.notes_json) if row else [],
        submitted_command=row.submitted_command if row else None,
    )


def _diff_lines(before: list[str], after: list[str]) -> Iterator[ReviewLine]:
    matcher = difflib.SequenceMatcher(None, before, after)
    for group in matcher.get_grouped_opcodes(n=3):
        for tag, old_start, old_end, new_start, new_end in group:
            if tag in {"replace", "delete"}:
                for n in range(old_start, old_end):
                    yield ReviewLine(
                        anchor=f"old:{n + 1}",
                        change="removed",
                        text=str(sanitize(before[n]))[:2000],
                    )
            for n in range(new_start, new_end):
                yield ReviewLine(
                    anchor=f"new:{n + 1}",
                    change="context" if tag == "equal" else "added",
                    text=str(sanitize(after[n]))[:2000],
                )


class ReviewWorkspace:
    def __init__(self, run: Run):
        snapshot, runtime = json.loads(run.snapshot_json), json.loads(run.runtime_json)
        if snapshot.get("execution_mode") == "simulated" or (
            snapshot.get("resolved_settings", {}).get("workspace_mode") == "worktree"
            and not runtime.get("workspace")
        ):
            raise AppError(
                "review_unavailable", "Для ревью нужен рабочий каталог реального запуска.", 409
            )
        workspace = effective_workspace(snapshot, runtime)
        base = workspace.get("git_head_sha")
        if not isinstance(base, str) or not base:
            raise AppError("review_unavailable", "У запуска нет исходного коммита Git.", 409)
        self.base = base
        _, normalized, dev, ino, repository = collect_workspace(workspace["workspace_path"])
        self.root = Path(normalized)
        if (
            not repository
            or [dev, ino] != [workspace.get("identity_dev"), workspace.get("identity_ino")]
            or workspace_scope(self.root, repository)["git_common_identity"]
            != workspace.get("scope", {}).get("git_common_identity")
        ):
            raise AppError("workspace_conflict", "Рабочая область запуска изменилась.", 409)
        tracked = run_git(
            self.root,
            [
                "diff",
                "--relative",
                "--name-only",
                "--no-ext-diff",
                "--no-textconv",
                "--no-renames",
                "-z",
                self.base,
                "--",
                ".",
            ],
        )
        others = run_git(self.root, ["ls-files", "--others", "--exclude-standard", "-z", "--", "."])
        allowed = runtime.get("git", {}).get("allowlist")
        if allowed is None:
            rules = [
                node.get("config", {}).get("allowlist", ["**"])
                for node in effective_snapshot(run)["graph"]["nodes"]
                if node["type"] == "GitCommit"
            ]
            # Dynamic expressions become concrete when the worker establishes its baseline.
            allowed = (
                [pattern for rule in rules if isinstance(rule, list) for pattern in rule]
                if rules
                else ["**"]
            )
        self.files = sorted(
            {
                p
                for p in (tracked + others).decode("utf-8").split("\0")
                if p and not _sensitive(p) and is_path_allowed(p, allowed)
            }
        )

    def file(self, path: str) -> ReviewFile:
        if path not in self.files:
            raise AppError("review_stale", "Файл отсутствует в текущем сравнении.", 409)
        old = b""
        tree = run_git(self.root, ["ls-tree", "-z", self.base, "--", ":(literal)" + path])
        if tree:
            mode, kind, oid = tree.split(b"\t", 1)[0].decode("ascii").split()
            if kind != "blob" or mode not in {"100644", "100755"}:
                raise AppError(
                    "review_file_unsupported",
                    "Для этого типа файла текстовый diff недоступен.",
                    409,
                )
            if int(run_git(self.root, ["cat-file", "-s", oid])) > FILE_LIMIT:
                raise AppError(
                    "review_file_unsupported", "Текстовый diff доступен для файлов до 64 КиБ.", 409
                )
            old = run_git(self.root, ["cat-file", "blob", oid])
        try:
            new = read_workspace_file(self.root, path, FILE_LIMIT)
            exists = True
        except FileNotFoundError:
            new, exists = b"", False
        except (OSError, ValueError):
            raise AppError(
                "review_file_unsupported", "Файл слишком большой или недоступен для чтения.", 409
            ) from None
        try:
            if b"\x00" in old + new:
                raise UnicodeError
            before, after = old.decode().splitlines(), new.decode().splitlines()
        except UnicodeError:
            raise AppError(
                "review_file_unsupported", "Для бинарных файлов текстовый diff недоступен.", 409
            ) from None
        lines = list(islice(_diff_lines(before, after), ROW_LIMIT + 1))
        return ReviewFile(
            path=path,
            lines=lines[:ROW_LIMIT],
            truncated=len(lines) > ROW_LIMIT,
            fingerprint=content_hash(
                [self.base, path, tree.hex(), exists, hashlib.sha256(new).hexdigest()]
            ),
        )


def _transport() -> GitTransport:
    return GitTransport(deadline=time.monotonic() + 20)


def read_review(session: Session, run_id: str, path: str | None = None) -> WorkspaceReview:
    run = get_or_404(session, Run, run_id)
    with using_transport(_transport()):
        workspace = ReviewWorkspace(run)
        return WorkspaceReview(
            base=workspace.base,
            files=workspace.files,
            file=workspace.file(path) if path else None,
            draft=_draft(session.get(RunReviewDraft, run.id)),
            targets=_targets(session, run),
        )


def checked_notes(run: Run, notes: list[ReviewNote]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    with using_transport(_transport()):
        workspace = ReviewWorkspace(run)
        files = {path: workspace.file(path) for path in {note.path for note in notes}}
    for note in notes:
        file = files[note.path]
        line = next((line for line in file.lines if line.anchor == note.anchor), None)
        if file.fingerprint != note.fingerprint or (note.anchor and not line):
            raise AppError(
                "review_stale", f"Сравнение для {note.path} изменилось. Обновите замечание.", 409
            )
        if not note.text.strip():
            raise AppError("review_invalid", "Введите текст замечания.", 422)
        body = note.model_dump(mode="json")
        if line:
            body["excerpt"] = line.text
        if body in result:
            raise AppError("review_invalid", "В списке есть одинаковые замечания.", 422)
        result.append(body)
    return result


def save_draft(session: Session, run_id: str, payload: SaveReviewDraft) -> ReviewDraft:
    begin_write(session)
    run = get_or_404(session, Run, run_id)
    row = session.get(RunReviewDraft, run.id)
    notes = to_json([note.model_dump(mode="json") for note in payload.notes])
    if row and row.notes_json == notes and row.revision in {payload.revision, payload.revision + 1}:
        return _draft(row)
    if payload.revision != (row.revision if row else 0):
        raise AppError("review_conflict", "Черновик уже изменён. Обновите ревью.", 409)
    previous_notes = _draft(row).notes
    kept = [note for note in previous_notes if note in payload.notes]
    if payload.notes and kept != payload.notes:
        checked_notes(run, payload.notes)
    if row is None:
        row = RunReviewDraft(run_id=run.id, revision=0)
        session.add(row)
    row.revision += 1
    row.notes_json, row.submitted_command = notes, None
    session.flush()
    return _draft(row)


def submit_draft(
    session: Session, run: Run, revision: object, command_id: str, execution: StepExecution
) -> list[dict[str, Any]]:
    row = session.get(RunReviewDraft, run.id)
    if type(revision) is not int or not row or revision != row.revision or row.submitted_command:
        raise AppError("review_conflict", "Выбранный черновик изменён или уже передан.", 409)
    draft = _draft(row)
    if not draft.notes:
        raise AppError("review_invalid", "Сначала сохраните замечания.", 422)
    result = checked_notes(run, draft.notes)
    record_artifact(
        session,
        run.id,
        ArtifactPayload(
            "git_review_submitted",
            body={
                "command_id": command_id,
                "revision": revision,
                "target_node_id": execution.node_id,
                "restarted_execution_id": execution.id,
                "notes": result,
            },
        ),
        source_kind="api",
        cycle_id=execution.cycle_id,
    )
    row.revision += 1
    row.submitted_command = command_id
    return result


def review_prompt(
    session: Session, run_id: str, saved: list[dict[str, Any]], *, verify: bool
) -> str:
    if verify:
        try:
            checked_notes(
                get_or_404(session, Run, run_id),
                [
                    ReviewNote.model_validate({k: v for k, v in note.items() if k != "excerpt"})
                    for note in saved
                ],
            )
        except AppError as error:
            raise AppError(
                "external_change_detected",
                "Перед исправлением нужно обновить ревью.",
                409,
                {"reason": error.code, "message": error.message},
            ) from error
    records = [{k: v for k, v in note.items() if k != "fingerprint"} for note in saved]
    return (
        "\n\nИсправь замечания пользователя к проверенной версии файлов в рамках разрешений этапа. "
        "Поле excerpt содержит цитату из файла. Соблюдай формат результата этапа.\n"
        + to_json(records)
    )
