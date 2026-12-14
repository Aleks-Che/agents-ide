"""Sequential fake engine with durable dispatch intents and generation fencing.

Every mutation is a short BEGIN IMMEDIATE transaction. Adapter calls, workspace
probes and retry delays run outside transactions. An expired owner is never
allowed to commit a result or dispatch another attempt; stage 5 reconciles it.
"""

from __future__ import annotations

import asyncio
import json
import random
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from jsonschema import Draft202012Validator
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from agents_ide import __version__
from agents_ide.adapters.base import (
    AdapterError,
    AgentAdapter,
    AgentAdapterRequest,
    AgentResult,
    ExternalOutcome,
    LLMAdapter,
    LLMAdapterRequest,
    LLMResult,
)
from agents_ide.adapters.fake import FakeAgentAdapter, FakeLLMAdapter, parse_fake_scenario
from agents_ide.adapters.history import tool_summaries
from agents_ide.domain.common import new_id, to_json, utc_now
from agents_ide.domain.contracts import RunState
from agents_ide.domain.graph_ast import (
    ASTError,
    ASTNode,
    EvaluationContext,
    Value,
    apply_assignments,
    evaluate,
    evaluate_truth,
    substitute,
)
from agents_ide.domain.graph_validation import check_version_features, validate_graph
from agents_ide.domain.schemas import RunCommand, WaitingReason
from agents_ide.domain.workspace import collect_workspace, workspace_scope
from agents_ide.engine import artifacts, context_sources, events, visits
from agents_ide.engine import commands as command_engine
from agents_ide.engine.queue import owned_job
from agents_ide.engine.run_configuration import effective_snapshot, harness_configuration_matches
from agents_ide.engine.stream_buffer import ProgressBatch, StreamEventBuffer
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    AgentSession,
    ArtifactManifest,
    CommandJournal,
    HarnessProfile,
    ProcessSupervision,
    ProviderConnection,
    QueueJob,
    Run,
    StepAttempt,
    StepExecution,
    WorkspaceReservation,
)
from agents_ide.security.secrets import SecretStore
from agents_ide.services.transactions import begin_write

if TYPE_CHECKING:
    from agents_ide.worker.processes import ProcessRegistry

INTERRUPT_SECONDS = 10.0
KILL_SECONDS = 5.0


class _GroupConfigurationChanged(Exception):
    """Restart candidate selection at a boundary, never replay an active call."""


def _build_http_llm() -> Any:
    """Late-bind :class:`HttpLLMAdapter` to avoid the engine/adapter cycle."""

    from agents_ide.adapters.llm_http import HttpLLMAdapter

    return HttpLLMAdapter()


@dataclass
class RunnerResult:
    final_state: RunState
    waiting_reason: WaitingReason | None = None


def build_runner(
    *,
    session_factory: sessionmaker[Session],
    worker_id: str,
    generation: int,
    data_dir: Path,
    secret_store: SecretStore | None,
    abort: threading.Event | None = None,
    registry: ProcessRegistry | None = None,
) -> Runner:
    return Runner(
        session_factory=session_factory,
        worker_id=worker_id,
        generation=generation,
        data_dir=data_dir,
        secret_store=secret_store,
        abort=abort,
        registry=registry,
    )


class Runner:
    def __init__(
        self,
        *,
        session_factory: sessionmaker[Session],
        worker_id: str,
        generation: int,
        data_dir: Path,
        secret_store: SecretStore | None,
        abort: threading.Event | None = None,
        registry: ProcessRegistry | None = None,
    ) -> None:
        self.session_factory = session_factory
        self.worker_id, self.generation = worker_id, generation
        self.data_dir, self.secret_store = Path(data_dir), secret_store
        self.abort = abort or threading.Event()
        self.registry = registry
        self.run_id = ""
        self.snapshot: dict[str, Any] = {}
        self.runtime: dict[str, Any] = {}
        self.nodes: dict[str, Any] = {}
        self.simulated = False
        self._attempt_id: str | None = None
        self._active_call: tuple[str, threading.Thread] | None = None
        self._current_evidence: dict[str, Any] = {}
        self._opencode_live: dict[str, Any] = {}
        self._codex_live: dict[str, Any] = {}
        self._antigravity_live: dict[str, Any] = {}
        from agents_ide.operations.storage import settings_for

        with session_factory() as session:
            self.enforce_limits = settings_for(session).enforce_execution_limits

    @contextmanager
    def _write(self) -> Iterator[tuple[Session, Run]]:
        if self.abort.is_set():
            raise AppError("queue_job_lost", "Worker запретил новые действия", 409)
        with self.session_factory() as session:
            begin_write(session, cancel=self.abort)
            owned_job(session, self.run_id, self.worker_id, self.generation)
            run = session.get(Run, self.run_id)
            if (
                run is None
                or run.worker_id != self.worker_id
                or run.worker_generation != self.generation
            ):
                raise AppError("queue_job_lost", "Поколение владельца изменилось", 409)
            reservation = session.scalar(
                select(WorkspaceReservation).where(
                    WorkspaceReservation.run_id == self.run_id,
                    WorkspaceReservation.released_at.is_(None),
                    WorkspaceReservation.owner_generation == self.generation,
                )
            )
            if reservation is None:
                raise AppError("queue_job_lost", "Нет резервации рабочего каталога", 409)
            # The API owns iteration budgets. Merge under the same write lock
            # as transitions so a running agent cannot overwrite a user's edit.
            self.runtime["loop_limits"] = json.loads(run.runtime_json).get("loop_limits", {})
            yield session, run
            if self.abort.is_set():
                raise AppError("queue_job_lost", "Worker запретил фиксацию результата", 409)
            session.commit()

    @property
    def finished_call_attempt_id(self) -> str | None:
        """Proof for dispatcher cleanup, independent of the shared worker PID."""
        if self._active_call and not self._active_call[1].is_alive():
            return self._active_call[0]
        return None

    @property
    def workspace_fingerprint_limit_bytes(self) -> int | None:
        from agents_ide.services.general_settings import workspace_fingerprint_limit_bytes

        # Read current settings so an existing waiting run can resume after a limit change.
        with self.session_factory() as session:
            return workspace_fingerprint_limit_bytes(session)

    def _event(
        self,
        session: Session,
        type_: str,
        payload: dict[str, Any],
        visit: visits.VisitState | None = None,
        attempt_id: str | None = None,
        command_id: str | None = None,
    ) -> None:
        events.append_event(
            session,
            self.run_id,
            type_,
            payload,
            generation=self.generation,
            simulated=self.simulated,
            node_id=visit.node_id if visit else None,
            execution_id=visit.execution_id if visit else None,
            attempt_id=attempt_id,
            command_id=command_id,
        )

    def _persist(self, run: Run) -> None:
        from agents_ide.services.run_selection import save_node_selection

        # Telemetry checkpoints also use this method outside _write(). Preserve
        # budgets edited while the provider was producing a progress event.
        self.runtime["loop_limits"] = json.loads(run.runtime_json).get("loop_limits", {})
        save_node_selection(self.runtime, run, self.snapshot)
        now = utc_now()
        active = self.runtime.get("active_since")
        if active is not None:
            self.runtime["duration_seconds"] = self.runtime.get("duration_seconds", 0) + max(
                0, now - active
            )
            self.runtime["active_since"] = now
        run.runtime_json = to_json(self.runtime)
        run.current_cycle_id = self.runtime.get("cycle_id")
        run.updated_at = now

    def _state(
        self, session: Session, run: Run, state: str, reason: WaitingReason | None = None
    ) -> RunnerResult:
        if state not in {"running", "pause_requested"}:
            from agents_ide.services.run_messages import close_messages

            close_messages(session, run)
        previous = run.state
        self._persist(run)
        now = utc_now()
        intervals = json.loads(run.active_intervals_json)
        from agents_ide.domain.active_intervals import close_interval

        interval_time, quality = close_interval(intervals, datetime.fromtimestamp(now, UTC))
        if state in {"running", "retry_wait", "recovering", "pause_requested", "stop_requested"}:
            intervals.append(
                {
                    "state": state,
                    "started_at": interval_time,
                    "ended_at": None,
                    "quality": quality,
                }
            )
            self.runtime["active_since"] = now
        else:
            self.runtime["active_since"] = None
        run.active_intervals_json = to_json(intervals)
        run.runtime_json = to_json(self.runtime)
        run.state, run.state_version = state, run.state_version + 1
        self.runtime["waiting_reason"] = reason.model_dump(mode="json") if reason else None
        self.runtime["waiting_code"] = reason.code if reason else None
        run.runtime_json = to_json(self.runtime)
        run.waiting_reason_json = to_json(reason.model_dump(mode="json")) if reason else None
        if state in {"completed", "failed", "cancelled"}:
            run.finished_at = now
            for reservation in session.scalars(
                select(WorkspaceReservation).where(
                    WorkspaceReservation.run_id == run.id,
                    WorkspaceReservation.released_at.is_(None),
                    WorkspaceReservation.owner_generation == self.generation,
                )
            ):
                reservation.released_at = now
        if state not in {
            "running",
            "retry_wait",
            "recovering",
            "pause_requested",
            "stop_requested",
        }:
            job = session.scalar(select(QueueJob).where(QueueJob.run_id == run.id))
            if job is not None:
                session.delete(job)
        self._event(
            session,
            "run.state_changed",
            {"from": previous, "to": state, "state_version": run.state_version},
        )
        if reason:
            self._event(
                session,
                "run.waiting_input",
                {
                    "from": previous,
                    "to": state,
                    "state_version": run.state_version,
                    "reason": reason.model_dump(mode="json"),
                    "allowed_actions": reason.allowed_actions,
                },
            )
        elif state in {"completed", "failed", "cancelled", "paused", "stopped"}:
            self._event(session, f"run.{state}", {})
        return RunnerResult(RunState(state), reason)

    def _waiting(
        self, code: str, details: dict[str, Any], visit: visits.VisitState | None = None
    ) -> RunnerResult:
        try:
            self._close_harness_live()
        except AppError as exc:
            if exc.code != "process_not_responding":
                raise
            # Cleanup must not erase the original failure or its attempt identity.
            # An unconfirmed writer always needs reconciliation before any retry.
            details = {**details, "shutdown_error": exc.code, "original_reason": code}
            code = "unknown_external_result"
        reason = WaitingReason.model_validate(
            {
                "code": code,
                "details": artifacts.sanitize(details),
                "allowed_actions": ["resolve", "resume", "pause", "stop", "cancel"],
            }
        )
        self.runtime["waiting_reason"] = reason.model_dump(mode="json")
        self.runtime["waiting_code"] = code
        self.runtime.pop("pending_agent_recovery", None)
        with self._write() as (session, run):
            # A response/error can arrive at the same time as a restart request.
            # Do not strand that accepted request by consuming the queue below.
            if session.scalar(
                select(CommandJournal.id)
                .where(
                    CommandJournal.run_id == run.id,
                    CommandJournal.status == "accepted",
                    CommandJournal.command_type == "restart_stage",
                )
                .limit(1)
            ) and (control := self._apply_controls(session, run)):
                return control
            if visit and visit.execution_id:
                execution = session.get(StepExecution, visit.execution_id)
                if execution and execution.status == "running":
                    execution.status = "waiting_input"
            run.resume_target_json = to_json(
                {
                    "action": "reconcile"
                    if code == "unknown_external_result"
                    else "retry_attempt"
                    if visit
                    else "dispatch_next",
                    "node_id": visit.node_id if visit else self.runtime.get("next_node_id"),
                    "execution_id": visit.execution_id if visit else None,
                    "retry_at": self.runtime.get("retry_at"),
                    "blockers": [code],
                }
            )
            if code == "limit_exceeded":
                self._event(session, "budget.exceeded", details, visit)
            return self._state(session, run, "waiting_input", reason)

    def execute(self, run_id: str) -> RunnerResult:
        while True:
            try:
                result = self._execute(run_id)
            finally:
                self._close_harness_live()
            if result.final_state != "queued":
                return result
            self._check_owned()

    def _execute(self, run_id: str) -> RunnerResult:
        self.run_id = run_id
        with self.session_factory() as session:
            row = session.get(Run, run_id)
            if row is None:
                raise AppError("run_not_found", "Run не найден", 404)
            if row.state not in {"queued", "recovering"}:
                return RunnerResult(RunState(row.state))
            self.snapshot = effective_snapshot(row)
            self.runtime = json.loads(row.runtime_json)
            from agents_ide.engine.worktrees import effective_workspace

            self.snapshot["workspace"] = effective_workspace(self.snapshot, self.runtime)
            target = json.loads(row.resume_target_json or "{}")
            recovering = row.state == "recovering"
            has_history = (
                session.scalar(
                    select(StepExecution.id).where(StepExecution.run_id == run_id).limit(1)
                )
                is not None
            )
        self.simulated = self.snapshot.get("execution_mode") == "simulated"
        graph = self.snapshot["graph"]
        self.nodes = {node["id"]: node for node in graph["nodes"]}
        if recovering or (has_history and not self.runtime.get("work")):
            return self._reconcile(target)
        if not self.runtime.get("work"):
            start = next((n["id"] for n in graph["nodes"] if n["type"] == "Start"), None)
            self.runtime = {
                **self.runtime,
                "next_node_id": start,
                "cycle_id": 1,
                "external_calls": 0,
                "visits": 0,
                "backward_transitions": 0,
                "duration_seconds": 0.0,
                "active_since": None,
                "loop_counts": {},
                "retry_at": None,
                "candidate_index": None,
                "candidate_history": [],
                "tokens_used": 0,
                "cost_estimated": 0.0,
                "budget_quality": "unknown",
                "work": {
                    "mode": "initial",
                    "feedback": "",
                    "plan_feedback": "",
                    "scope": "main",
                    "cycle_id": 1,
                    "current_plan_item_id": None,
                    "plan_item_ids": [],
                    "completed_items": [],
                    "remaining_items": [],
                },
            }
        with self._write() as (session, run):
            if run.state != "queued":
                return RunnerResult(RunState(run.state))
            run.started_at = run.started_at or utc_now()
            self._state(session, run, "running")
            self._event(
                session,
                "run.resumed" if has_history else "run.started",
                {"worker_id": self.worker_id, "generation": self.generation},
            )
        return self._continue_loop()

    def _reconcile(self, target: dict[str, Any]) -> RunnerResult:
        """Recover durable results; never infer no effect from an exited process."""
        from agents_ide.worker.processes import recovery_evidence

        evidence = recovery_evidence(self.session_factory, self.run_id, target)
        if evidence["stopped"]:
            with self._write() as (session, run):
                if run.stop_goal in {"cancelled", "stopped"} and (
                    control := self._apply_controls(session, run)
                ):
                    return control
            from agents_ide.engine.stage8 import reconcile_git

            try:
                if reconcile_git(self):
                    target["blockers"] = [
                        code
                        for code in target.get("blockers", [])
                        if code != "unknown_external_result"
                    ]
            except AppError as exc:
                if exc.code in {"queue_job_lost", "database_unavailable"}:
                    raise
                return self._waiting(
                    "external_change_detected"
                    if exc.code == "external_change_detected"
                    else "unknown_external_result",
                    {"reason": exc.code},
                )
        if evidence["stopped"] and not self.runtime.get("work"):
            with self.session_factory() as session:
                has_work = session.scalar(
                    select(StepExecution.id).where(StepExecution.run_id == self.run_id).limit(1)
                )
                has_process = session.scalar(
                    select(ProcessSupervision.id)
                    .where(ProcessSupervision.run_id == self.run_id)
                    .limit(1)
                )
            if not has_work and not has_process:
                with self._write() as (session, run):
                    if target.get("restored_backup"):
                        run.resume_target_json = to_json(
                            {"action": "dispatch_next", "blockers": []}
                        )
                        return self._state(session, run, "paused")
                    run.state, run.resume_target_json = "queued", None
                    run.state_version += 1
                    self._event(
                        session,
                        "run.state_changed",
                        {
                            "from": "recovering",
                            "to": "queued",
                            "state_version": run.state_version,
                            "reason": "no_dispatch_intent",
                        },
                    )
                return self.execute(self.run_id)
        with self._write() as (session, run):
            intervals = json.loads(run.active_intervals_json)
            if intervals and intervals[-1]["ended_at"] is None:
                intervals[-1]["quality"] = "estimated"
                run.active_intervals_json = to_json(intervals)
            # Include every unfinished attempt, even when an old checkpoint lost its ID.
            for process in session.scalars(
                select(ProcessSupervision).where(
                    ProcessSupervision.run_id == self.run_id,
                    ProcessSupervision.finished_at.is_(None),
                )
            ):
                process.state = "finished" if evidence["stopped"] else "unknown"
                process.finished_at = utc_now() if evidence["stopped"] else None
            attempts = [
                attempt
                for attempt in list(
                    session.scalars(
                        select(StepAttempt)
                        .join(StepExecution)
                        .where(
                            StepExecution.run_id == self.run_id,
                            StepAttempt.status.in_(
                                ["prepared", "running", "unknown", "waiting_input"]
                            ),
                        )
                    )
                )
                if attempt.id not in self.runtime.get("retry_authorized_attempts", [])
                and attempt.id not in self.runtime.get("agent_recovery_attempts", {})
            ]
            for attempt in attempts:
                if attempt.status in {"prepared", "running"}:
                    attempt.status = "unknown"
                    attempt.external_outcome = "unknown"
                if evidence["stopped"] and attempt.finished_at is None:
                    attempt.finished_at = utc_now()
                execution = session.get(StepExecution, attempt.execution_id)
                if execution:
                    execution.status = "waiting_input"
            self.runtime["recovery_evidence"] = evidence
            self._event(session, "run.reconciling", {"evidence": evidence})
            if not evidence["stopped"] or attempts or not self.runtime.get("work"):
                code = "unknown_external_result"
                target.update(
                    {
                        "action": "reconcile",
                        "blockers": [code],
                        "execution_id": run.current_execution_id or target.get("execution_id"),
                        "node_id": run.current_node_id or target.get("node_id"),
                    }
                )
                run.resume_target_json = to_json(target)
                reason = WaitingReason(
                    code="unknown_external_result",
                    details=evidence,
                    allowed_actions=["resolve", "stop", "cancel"],
                )
                return self._state(session, run, "waiting_input", reason)
            # The cursor/result and retry position are durable. Work is safe to
            # continue only after the previous owner and its local tree stopped.
            target["action"] = target.get("previous_action") or "dispatch_next"
            target["blockers"] = [
                code for code in target.get("blockers", []) if code != "owner_expired"
            ]
            run.resume_target_json = to_json(target)
            if failed := self._recover_saved_failure(session, run):
                return failed
            if target.get("restored_backup"):
                target.pop("restored_backup", None)
                run.resume_target_json = to_json(target)
                return self._state(session, run, "paused")
            self._state(session, run, "running")
        return self._continue_loop()

    def _recover_saved_failure(self, session: Session, run: Run) -> RunnerResult | None:
        attempt = (
            session.get(StepAttempt, run.current_attempt_id) if run.current_attempt_id else None
        )
        if attempt is None or attempt.status != "failed":
            return None
        if attempt.id in self.runtime.get("retry_authorized_attempts", []):
            return None
        if attempt.id in self.runtime.get("agent_recovery_attempts", {}):
            return None
        if self.runtime.get("json_reprocessing", {}).get("attempt_id") == attempt.id:
            return None
        details = json.loads(attempt.error_details_json or "{}")
        if attempt.external_outcome == "unavailable" and details.get("can_handoff"):
            return None  # Terminal agent rejection; durable cursor continues existing work.
        if attempt.external_outcome == "unavailable" and details.get("can_fallback"):
            return None  # Finished LLM call; the next candidate was saved atomically.
        if (
            attempt.external_outcome in {"retryable_failure", "unavailable"}
            and attempt.retry_safety == "safe"
            and details.get("no_effect")
        ):
            return None  # _save_attempt persisted the retry/fallback cursor atomically.
        code = "unknown_external_result"
        if attempt.external_outcome in {"succeeded", "invalid_format"}:
            code = "invalid_response_format"
        elif attempt.external_outcome == "permission_denied":
            code = "permission_required"
        elif (
            attempt.external_outcome == "confirmed_failure"
            and details.get("no_effect")
            and attempt.retry_safety == "safe"
        ):
            if attempt.error_code != "configuration_invalid":
                execution = session.get(StepExecution, attempt.execution_id)
                assert execution is not None
                execution.status, execution.finished_at = "failed", utc_now()
                return self._state(session, run, "failed")
            code = "configuration_invalid"
        target = json.loads(run.resume_target_json or "{}")
        target.update(
            action="reconcile" if code == "unknown_external_result" else "retry_attempt",
            execution_id=attempt.execution_id,
            blockers=[code],
        )
        run.resume_target_json = to_json(target)
        execution = session.get(StepExecution, attempt.execution_id)
        if execution:
            execution.status = "waiting_input"
        reason = WaitingReason.model_validate(
            {
                "code": code,
                "details": {"attempt_id": attempt.id},
                "allowed_actions": ["resolve", "stop", "cancel"],
            }
        )
        return self._state(session, run, "waiting_input", reason)

    def _continue_loop(self) -> RunnerResult:
        graph = self.snapshot["graph"]
        report = validate_graph(graph, inputs=self.snapshot["input"]["values"])
        check_version_features(
            self.snapshot["schema_version"], self.snapshot.get("required_features", []), report
        )
        if (
            not report.ok
            or self.snapshot.get("engine_version") != __version__
            or (
                self.snapshot.get("dependencies", {}).get("model_groups")
                and self.snapshot["dependencies"].get("model_selection_version") != 1
            )
        ):
            return self._waiting(
                "schema_unsupported", {"errors": [e.to_dict() for e in report.errors]}
            )
        try:
            from agents_ide.operations.storage import check_capacity

            if control := self._controls():
                return control
            if maintenance := self._maintenance_pause():
                return maintenance
            with self.session_factory() as session:
                check_capacity(session, self.run_id)
            from agents_ide.engine.worktrees import prepare_worktree

            prepare_worktree(self)
            self._workspace_check()
            paused_hash = self.runtime.get("git_paused_workspace_hash")
            if paused_hash:
                from agents_ide.engine.context_sources import workspace_hash

                if (
                    workspace_hash(
                        Path(self.snapshot["workspace"]["workspace_path"]),
                        max_bytes=self.workspace_fingerprint_limit_bytes,
                    )
                    != paused_hash
                ):
                    return self._waiting(
                        "external_change_detected", {"reason": "files_changed_while_paused"}
                    )
                self.runtime.pop("git_paused_workspace_hash")
            from agents_ide.engine.stage8 import prepare_git

            prepare_git(self)
            agent, llm = self._build_adapters(self.snapshot)
            while self.runtime.get("next_node_id") is not None:
                if control := self._controls():
                    return control
                if maintenance := self._maintenance_pause():
                    return maintenance
                with self.session_factory() as session:
                    check_capacity(session, self.run_id)
                node = self.nodes[self.runtime["next_node_id"]]
                with self.session_factory() as session:
                    run = session.get(Run, self.run_id)
                    assert run is not None
                    target = json.loads(run.resume_target_json or "{}")
                    blockers = target.get("blockers", [])
                    if blockers:
                        reason = self.runtime.get("waiting_reason") or {
                            "code": blockers[0],
                            "details": {},
                        }
                        blocked_reason = str(reason["code"])
                        blocked_details = reason.get("details", {})
                    else:
                        blocked_reason, blocked_details = "", {}
                    current = (
                        session.get(StepExecution, run.current_execution_id)
                        if run.current_execution_id
                        else None
                    )
                    reuse = bool(
                        current
                        and current.node_id == node["id"]
                        and (current.status != "succeeded" or target.get("blocked_edge"))
                    )
                if blocked_reason:
                    return self._waiting(blocked_reason, blocked_details)
                if not reuse and (limit := self._limit("visits")):
                    return self._waiting("limit_exceeded", {"limit": limit})
                with self._write() as (session, run):
                    if run.state == "stop_requested":
                        # A command arrived after the loop's control check.
                        # Stop the old executor before entering another stage.
                        continue
                    if reuse:
                        execution = session.get(StepExecution, run.current_execution_id)
                        assert execution is not None
                        visit = visits.VisitState(
                            self.run_id,
                            node["id"],
                            execution.visit_index,
                            execution.cycle_id,
                            scope=execution.scope,
                            attempt_index=execution.attempt_count,
                            execution_id=execution.id,
                        )
                        execution.status = "running"
                        if failed := self._recover_saved_failure(session, run):
                            return failed
                    else:
                        visit = visits.VisitState(
                            self.run_id,
                            node["id"],
                            visits.next_visit_index(session, self.run_id, node["id"]),
                            self.runtime["cycle_id"],
                            scope=self.runtime["work"]["scope"],
                        )
                        visits.create_execution(session, visit)
                        self.runtime.setdefault("stage_work_checkpoints", {})[
                            visit.execution_id
                        ] = json.loads(to_json(self.runtime["work"]))
                        self.runtime["visits"] += 1
                        self.runtime.update(
                            candidate_index=None,
                            candidate_history=[],
                            candidate_retries=0,
                            selection_round=0,
                            next_candidate_index=0,
                            retry_at=None,
                            server_retries=0,
                            logical_evidence_hash=None,
                            agent_handoff=None,
                        )
                        run.current_node_id, run.current_execution_id, run.current_attempt_id = (
                            node["id"],
                            visit.execution_id,
                            None,
                        )
                        self._event(
                            session,
                            "node.entered",
                            {"visit_index": visit.visit_index, "cycle_id": visit.cycle_id},
                            visit,
                        )
                    self._persist(run)
                result: AgentResult | LLMResult | None = None
                if node["type"] in {"AgentTask", "LLMRequest"}:
                    if reuse and (reprocessed := self._reprocess_saved_json(node, visit)):
                        return reprocessed
                    result = self._saved_result(visit) if reuse else None
                    if result is None:
                        external = self._external(
                            node, visit, agent if node["type"] == "AgentTask" else llm
                        )
                        if isinstance(external, RunnerResult):
                            return external
                        result = external
                elif node["type"] == "Command":
                    if self.simulated:
                        return self._waiting(
                            "configuration_invalid",
                            {"reason": "simulated_command_unsupported", "node_id": node["id"]},
                            visit,
                        )
                    result = self._saved_result(visit) if reuse else None
                    if result is None:
                        external = self._command_node(node, visit)
                        if isinstance(external, RunnerResult):
                            return external
                        result = external
                elif node["type"] == "CollectContext":
                    if self.simulated:
                        return self._waiting(
                            "configuration_invalid",
                            {"reason": "simulated_collect_unsupported", "node_id": node["id"]},
                            visit,
                        )
                    result = self._saved_result(visit) if reuse else None
                    if result is None:
                        external = self._collect_node(node, visit)
                        if isinstance(external, RunnerResult):
                            return external
                        result = external
                elif node["type"] == "GitCommit":
                    if self.simulated:
                        # GitCommit is meaningful only for the user's real
                        # checkout. The fake/private workspace has no shared
                        # history, so we treat the node as a no-op with an
                        # explicit waiting reason to make this explicit.
                        return self._waiting(
                            "configuration_invalid",
                            {"reason": "simulated_commit_unsupported", "node_id": node["id"]},
                            visit,
                        )
                    result = self._saved_result(visit) if reuse else None
                    if result is None:
                        external = self._git_commit_node(node, visit)
                        if isinstance(external, RunnerResult):
                            return external
                        result = external
                elif node["type"] == "PlanControl":
                    result = self._saved_result(visit) if reuse else None
                    if result is None:
                        external = self._plan_control_node(node, visit)
                        if isinstance(external, RunnerResult):
                            return external
                        result = external
                if finished := self._finish_visit(node, visit, result):
                    return finished
            return RunnerResult(RunState.COMPLETED)
        except ASTError as exc:
            return self._waiting(
                "configuration_invalid",
                {
                    "reason": "runtime_expression_invalid",
                    "message": str(exc),
                },
            )
        except AppError as exc:
            if exc.code in {"queue_job_lost", "database_unavailable"}:
                raise
            if exc.code == "limit_exceeded":
                from agents_ide.services.run_controls import unsettled_attempts

                with self.session_factory() as session:
                    quota_run = session.get(Run, self.run_id)
                    unsettled = bool(quota_run and unsettled_attempts(session, quota_run))
                if unsettled:
                    # An external call may have completed before its result hit
                    # the quota. Keep its durable intent for recovery, never replay.
                    raise
                return self._waiting("limit_exceeded", exc.details or {})
            return self._waiting(
                exc.code
                if exc.code
                in {
                    "external_change_detected",
                    "unknown_external_result",
                    "process_not_responding",
                    "missing_data",
                    "no_progress",
                    "signing_required",
                    "limit_exceeded",
                }
                else "workspace_conflict"
                if exc.code in {"workspace_conflict", "path_invalid", "path_unavailable"}
                else "configuration_invalid",
                {"reason": exc.code, "message": str(exc), "details": exc.details or {}},
            )
        except (ValueError, OSError, KeyError):
            return self._waiting(
                "configuration_invalid", {"reason": "runtime_configuration_invalid"}
            )

    def _node_config(self, node_id: str) -> dict[str, Any]:
        config: dict[str, Any] = self.snapshot["dependencies"]["nodes"][node_id]
        processing = self.runtime.get("json_processing_overrides", {}).get(node_id)
        return {**config, "json_processing": processing} if processing is not None else config

    def _reprocess_saved_json(
        self, node: dict[str, Any], visit: visits.VisitState
    ) -> RunnerResult | None:
        pending = self.runtime.get("json_reprocessing")
        if not pending:
            return None
        with self.session_factory() as session:
            attempt = session.get(StepAttempt, pending["attempt_id"])
            artifact = session.get(ArtifactManifest, pending["source_artifact_id"])
            if (
                attempt is None
                or attempt.execution_id != visit.execution_id
                or attempt.status != "failed"
                or attempt.external_outcome != "succeeded"
                or artifact is None
                or artifact.step_attempt_id != attempt.id
                or artifact.run_id != self.run_id
            ):
                raise AppError("result_missing", "Ответ для повторной обработки недоступен", 409)
            attempt_id = attempt.id
            source = json.loads(artifact.body_json or "{}")
            request = session.get(ArtifactManifest, attempt.request_artifact_id)
            if not request or not request.body_json or not isinstance(source.get("raw_text"), str):
                raise AppError("result_missing", "Контекст сохранённого ответа недоступен", 409)
            self._current_evidence = (
                json.loads(request.body_json).get("context", {}).get("evidence", {})
            )
        result = LLMResult(
            ExternalOutcome.SUCCEEDED, source["raw_text"], None, source.get("decision")
        )
        error = self._normalize_result(self._node_config(node["id"]), result)
        with self._write() as (session, run):
            attempt = session.get(StepAttempt, attempt_id)
            assert attempt is not None and run.current_attempt_id == attempt_id
            artifact = self._artifact(
                session,
                visit,
                "llm_response",
                {
                    "raw_text": result.raw_text,
                    "validated": None if error else result.validated_result,
                    "decision": None if error else result.decision,
                    "error_code": error,
                    "reprocessed_from": pending["source_artifact_id"],
                    "json_processing": self._node_config(node["id"])["json_processing"],
                },
                attempt_id,
            )
            artifact.source_ref = pending["command_id"]
            attempt.result_artifact_id = artifact.id
            attempt.status, attempt.error_code = ("failed", error) if error else ("succeeded", None)
            self.runtime.pop("json_reprocessing", None)
            self._event(
                session,
                "attempt.result_reprocessed",
                {
                    "source_artifact_id": pending["source_artifact_id"],
                    "result_ref": artifact.id,
                    "error_code": error,
                },
                visit,
                attempt_id,
                command_id=pending["command_id"],
            )
            self._persist(run)
        if error:
            return self._waiting(
                "invalid_response_format",
                {
                    "node_id": node["id"],
                    "attempt_id": attempt_id,
                    "reason": error,
                },
                visit,
            )
        return None

    def _saved_result(self, visit: visits.VisitState) -> LLMResult | None:
        with self.session_factory() as session:
            attempt = session.scalar(
                select(StepAttempt)
                .where(StepAttempt.execution_id == visit.execution_id)
                .order_by(StepAttempt.attempt_index.desc())
                .limit(1)
            )
            if attempt is None or attempt.status != "succeeded" or not attempt.result_artifact_id:
                return None
            artifact = session.get(ArtifactManifest, attempt.result_artifact_id)
            if artifact is None or not artifact.body_json:
                raise AppError("result_missing", "Сохранённый результат недоступен", 409)
            body = json.loads(artifact.body_json)
            return LLMResult(
                ExternalOutcome.SUCCEEDED, body["raw_text"], body["validated"], body["decision"]
            )

    def _limits(self) -> dict[str, int]:
        from agents_ide.engine.policy import effective_limits

        return effective_limits(self.snapshot, self.runtime)

    def _limit(self, operation: str) -> str | None:
        if not self.enforce_limits:
            return None
        limits = self._limits()
        key = {"visits": "max_node_visits", "external_calls": "max_calls"}.get(operation)
        if key and self.runtime[operation] >= limits[key]:
            return key
        return None

    def _workspace_check(self) -> None:
        workspace = self.snapshot["workspace"]
        _, normalized, dev, ino, git = collect_workspace(workspace["workspace_path"])
        if [dev, ino] != [workspace["identity_dev"], workspace["identity_ino"]] or workspace_scope(
            Path(normalized), git
        ).get("git_common_identity") != workspace["scope"].get("git_common_identity"):
            raise AppError("workspace_conflict", "Рабочий каталог изменился после Start", 409)
        expected_head = self.runtime.get("git", {}).get("head", workspace.get("git_head_sha"))
        if git and expected_head and git.head_sha != expected_head:
            raise AppError(
                "external_change_detected",
                "Git HEAD изменился после Start",
                409,
                {"check": "head", "expected_head": expected_head, "current_head": git.head_sha},
            )
        if workspace.get("branch") and (not git or git.default_branch != workspace["branch"]):
            raise AppError(
                "external_change_detected",
                "Ветка worktree изменилась после Start",
                409,
                {
                    "check": "branch",
                    "expected_branch": workspace["branch"],
                    "current_branch": git.default_branch if git else None,
                },
            )
        if self.simulated:
            from agents_ide.engine.workspace_checkpoint import fingerprint

            current = fingerprint(self.data_dir / "simulated" / self.run_id)
            if self.runtime.get("workspace_fingerprint", current) != current:
                raise AppError(
                    "external_change_detected", "Файлы simulation изменены вне попытки", 409
                )

    def _build_adapters(self, snapshot: dict[str, Any]) -> tuple[AgentAdapter, LLMAdapter]:
        if not self.simulated:
            # Real LLM calls use the pinned connection per candidate; the base
            # agent adapter returns an unimplemented instance. The runner
            # selects the actual harness adapter per candidate via
            # ``_agent_adapter_for``.
            return AgentAdapter(), _build_http_llm()
        root = self.data_dir.resolve() / "simulated"
        workspace = root / self.run_id
        workspace.mkdir(parents=True, exist_ok=True)
        if root.resolve() != root or workspace.resolve() != workspace:
            raise AppError("path_violation", "Каталог simulation перенаправлен", 409)
        scenario = parse_fake_scenario(snapshot.get("fake_scenario"))
        self._fake_scenario = scenario
        return FakeAgentAdapter(scenario, workspace), FakeLLMAdapter(scenario, workspace)

    def _agent_adapter_for(
        self, candidate: dict[str, Any], request: AgentAdapterRequest
    ) -> AgentAdapter:
        profile_id = str(candidate.get("harness_profile_id") or "")
        profile = self.snapshot["dependencies"]["harness_profiles"].get(profile_id, {})
        harness_kind = profile.get("harness_kind")
        from agents_ide.domain.harness_settings import effective_settings

        node = next(
            n
            for n in self.snapshot["graph"]["nodes"]
            if n["id"] == request.context_package["__node_id__"]
        )
        profile = {
            **profile,
            "settings": effective_settings(
                harness_kind, profile.get("settings", {}), node.get("config", {})
            ),
        }
        if harness_kind == "opencode":
            return self._opencode_adapter(profile_id, profile, request)
        if harness_kind == "codex":
            return self._codex_adapter(profile_id, profile, request)
        if harness_kind == "antigravity":
            return self._antigravity_adapter(profile_id, profile, request)
        raise AppError("configuration_invalid", "harness_adapter_unimplemented", 409)

    def _ensure_supervisor(self) -> Any:
        from agents_ide.worker.processes import ProcessRegistry, ProcessSupervisor

        if self.registry is None:
            self.registry = ProcessRegistry()
        return ProcessSupervisor(
            self.session_factory,
            self.registry,
            self.run_id,
            self.worker_id,
            self.generation,
        )

    def _opencode_adapter(
        self,
        profile_id: str,
        profile: dict[str, Any],
        request: AgentAdapterRequest,
    ) -> AgentAdapter:
        from agents_ide.adapters.opencode import OpenCodeAdapter
        from agents_ide.engine.opencode_runtime import OpenCodeRuntime, validate_settings

        validate_settings(profile.get("settings", {}))
        runtime = self._opencode_live.get(profile_id)
        if runtime and runtime.permission_mode != profile["settings"]["permission_mode"]:
            self._close_harness_live()
            runtime = None
        if runtime is None:
            # There is at most one OpenCode listener per Run. A completed
            # candidate cannot leave another server alive during profile fallback.
            self._close_harness_live()
            runtime = OpenCodeRuntime.start(
                supervisor=self._ensure_supervisor(),
                executable=str(profile.get("executable_path") or ""),
                workspace_path=Path(request.workspace_path),
                attempt_id=self._attempt_id,
                check_owned=self._check_owned,
                stop_event=request.stop_event,
                permission_mode=profile["settings"]["permission_mode"],
            )
            self._opencode_live[profile_id] = runtime
            with self._write() as (session, run):
                self.runtime.setdefault("opencode_runtimes", {})[profile_id] = runtime.to_dict()
                self._event(
                    session,
                    "agent.server_started",
                    runtime.to_dict(),
                    attempt_id=self._attempt_id,
                )
                self._persist(run)
        native_session = runtime.session()
        return OpenCodeAdapter(
            session=replace(
                native_session, settings={**native_session.settings, **profile["settings"]}
            )
        )

    def _codex_adapter(
        self,
        profile_id: str,
        profile: dict[str, Any],
        request: AgentAdapterRequest,
    ) -> AgentAdapter:
        from agents_ide.adapters.codex import CodexAdapter
        from agents_ide.engine.codex_runtime import CodexRuntime, validate_settings

        validate_settings(profile.get("settings", {}))
        runtime = self._codex_live.get(profile_id)
        if runtime is None or not runtime.stream.is_alive():
            self._close_harness_live()
            runtime = CodexRuntime.start(
                supervisor=self._ensure_supervisor(),
                executable=str(profile.get("executable_path") or ""),
                workspace_path=Path(request.workspace_path),
                attempt_id=self._attempt_id,
                check_owned=self._check_owned,
                stop_event=request.stop_event,
            )
            self._codex_live[profile_id] = runtime
            with self._write() as (session, run):
                self.runtime.setdefault("codex_runtimes", {})[profile_id] = runtime.to_dict()
                self._event(
                    session,
                    "agent.server_started",
                    runtime.to_dict(),
                    attempt_id=self._attempt_id,
                )
                self._persist(run)
        return CodexAdapter(
            stream=runtime.stream,
            session=replace(
                runtime.session(), settings={**runtime.session().settings, **profile["settings"]}
            ),
        )

    @staticmethod
    def _antigravity_launch_key(settings: dict[str, Any]) -> tuple[Any, ...]:
        return (
            settings.get("client_variant", "cli"),
            settings.get("gemini_dir"),
            settings.get("app_data_dir"),
            bool(settings.get("sandbox")),
            settings.get("permission_mode") == "bypass",
            settings.get("cloud_code_endpoint"),
            tuple(settings.get("extra_args") or ()),
        )

    def _antigravity_adapter(
        self,
        profile_id: str,
        profile: dict[str, Any],
        request: AgentAdapterRequest,
    ) -> AgentAdapter:
        from agents_ide.adapters.antigravity import AntigravityAdapter
        from agents_ide.engine.antigravity_runtime import AntigravityRuntime, validate_settings

        settings = dict(profile.get("settings", {}))
        validate_settings(settings, execution=True)
        runtime = self._antigravity_live.get(profile_id)
        if runtime is not None and (
            not runtime.is_alive()
            or self._antigravity_launch_key(runtime.settings)
            != self._antigravity_launch_key(settings)
        ):
            self._close_harness_live()
            runtime = None
        if runtime is None:
            self._close_harness_live()
            runtime = AntigravityRuntime.start(
                supervisor=self._ensure_supervisor(),
                executable=str(profile.get("executable_path") or ""),
                workspace_path=Path(request.workspace_path),
                settings=settings,
                attempt_id=self._attempt_id,
                check_owned=self._check_owned,
                stop_event=request.stop_event,
            )
            self._antigravity_live[profile_id] = runtime
            with self._write() as (session, run):
                self.runtime.setdefault("antigravity_runtimes", {})[profile_id] = runtime.to_dict()
                self._event(
                    session,
                    "agent.server_started",
                    runtime.to_dict(),
                    attempt_id=self._attempt_id,
                )
                self._persist(run)
        return AntigravityAdapter(
            runtime=runtime,
            settings=settings,
        )

    def _agent_session_key(self, candidate: dict[str, Any], role: str) -> str:
        from hashlib import sha256

        return sha256(
            to_json(
                {
                    "candidate": candidate,
                    "role": role,
                    "scope": self.runtime["work"].get("scope"),
                    "directory": self.snapshot["workspace"],
                    "harness_settings": self.nodes.get(
                        str(self.runtime.get("next_node_id", "")), {}
                    )
                    .get("config", {})
                    .get("harness_settings", {}),
                }
            ).encode()
        ).hexdigest()

    def _close_opencode(self) -> None:
        for runtime in self._opencode_live.values():
            runtime.close()
        self._opencode_live.clear()

    def _close_codex(self) -> None:
        for runtime in self._codex_live.values():
            runtime.close()
        self._codex_live.clear()

    def _close_antigravity(self) -> None:
        for runtime in self._antigravity_live.values():
            runtime.close()
        self._antigravity_live.clear()

    def _close_harness_live(self) -> None:
        self._close_opencode()
        self._close_codex()
        self._close_antigravity()

    def _context(self, session: Session) -> EvaluationContext:
        work = {key: Value.of(value) for key, value in self.runtime["work"].items()}
        return EvaluationContext(
            inputs={
                key: Value.of(value) for key, value in self.snapshot["input"]["values"].items()
            },
            latest=visits.load_latest_results(
                session,
                self.run_id,
                self.runtime["cycle_id"],
                self.nodes,
                scope=self.runtime["work"]["scope"],
            ),
            work=work,
            known_node_ids=frozenset(self.nodes),
            project={
                "id": Value.of(self.snapshot["workspace"]["project_id"]),
                "path": Value.of(self.snapshot["workspace"]["workspace_path"]),
            },
            run={
                "id": Value.of(self.run_id),
                "cycle_id": Value.of(self.runtime["cycle_id"]),
                "remaining_limits": Value.of(
                    {
                        "max_calls": max(
                            0, self._limits()["max_calls"] - self.runtime["external_calls"]
                        )
                        if self.enforce_limits
                        else None
                    }
                ),
            },
            cycle_id=self.runtime["cycle_id"],
            scope=self.runtime["work"]["scope"],
        )

    def _maintenance_pause(self) -> RunnerResult | None:
        if not (self.data_dir / "runtime/maintenance-request").exists():
            return None
        self._close_harness_live()
        if self.runtime.get("git") and not self.simulated:
            from agents_ide.engine.context_sources import workspace_hash

            checkpoint_hash = workspace_hash(
                Path(self.snapshot["workspace"]["workspace_path"]),
                max_bytes=self.workspace_fingerprint_limit_bytes,
            )
            if checkpoint_hash is None:
                raise AppError("missing_data", "Workspace checkpoint unavailable", 409)
            self.runtime["git_paused_workspace_hash"] = checkpoint_hash
        with self._write() as (session, run):
            target = json.loads(run.resume_target_json or "{}")
            target.setdefault("action", "dispatch_next")
            target.setdefault("node_id", self.runtime.get("next_node_id"))
            target.setdefault("blockers", [])
            run.resume_target_json = to_json(target)
            return self._state(session, run, "paused")

    def _controls(self, *, allow_pause: bool = True) -> RunnerResult | None:
        if not self._stop_processes_if_requested():
            return self._waiting("process_not_responding", {"reason": "local_tree_alive"})
        checkpoint_hash = self._control_checkpoint()
        with self._write() as (session, run):
            return self._apply_controls(
                session, run, allow_pause=allow_pause, checkpoint_hash=checkpoint_hash
            )

    def _control_checkpoint(self) -> str | None:
        # Reading a large workspace while holding BEGIN IMMEDIATE starves the
        # worker heartbeat and can turn STOP into lost ownership / recovery.
        if self.simulated or not self.runtime.get("git"):
            return None
        with self.session_factory() as session:
            run = session.get(Run, self.run_id)
            needed = (
                run
                and run.state in {"pause_requested", "stop_requested"}
                and run.stop_goal != "cancelled"
            )
        if not needed:
            return None
        checkpoint_hash = context_sources.workspace_hash(
            Path(self.snapshot["workspace"]["workspace_path"]),
            max_bytes=self.workspace_fingerprint_limit_bytes,
        )
        if checkpoint_hash is None:
            raise AppError("missing_data", "Workspace checkpoint unavailable", 409)
        return checkpoint_hash

    def _stop_processes_if_requested(self, *, terminal: bool = False) -> bool:
        if self.registry is None or not self.registry.by_run(self.run_id):
            return True
        with self.session_factory() as session:
            run = session.get(Run, self.run_id)
            requested = run is not None and (
                run.state == "stop_requested" or run.stop_goal in {"cancelled", "stopped"}
            )
            paused = run is not None and run.state == "pause_requested"
        if terminal or requested or paused:
            self._close_harness_live()
        if terminal or requested:
            from agents_ide.worker.processes import ProcessSupervisor

            return ProcessSupervisor(
                self.session_factory, self.registry, self.run_id, self.worker_id, self.generation
            ).stop()
        return True

    def _apply_controls(
        self,
        session: Session,
        run: Run,
        *,
        allow_pause: bool = True,
        checkpoint_hash: str | None = None,
    ) -> RunnerResult | None:
        from agents_ide.services.run_controls import unsettled_attempts

        commands = list(
            session.scalars(
                select(CommandJournal)
                .where(
                    CommandJournal.run_id == run.id,
                    CommandJournal.status == "accepted",
                    CommandJournal.command_type.in_(["pause", "stop", "cancel", "restart_stage"]),
                )
                .order_by(CommandJournal.sequence)
            )
        )
        relevant = [c for c in commands if allow_pause or c.command_type != "pause"]
        if not relevant:
            return None
        chosen = max(
            relevant,
            key=lambda c: (
                {"pause": 1, "restart_stage": 2, "stop": 3, "cancel": 4}[c.command_type],
                c.sequence,
            ),
        )
        if chosen.command_type == "restart_stage":
            from agents_ide.services.run_controls import command_event
            from agents_ide.services.stage_restart import apply_restart
            from agents_ide.worker.processes import stored_processes_stopped

            self._persist(run)
            if not stored_processes_stopped(session, run):
                reason = WaitingReason(
                    code="unknown_external_result",
                    details={"reason": "restart_waiting_for_process_stop"},
                    allowed_actions=["resolve", "stop", "cancel"],
                )
                target = json.loads(run.resume_target_json or "{}")
                target["blockers"] = list(
                    dict.fromkeys(
                        [
                            *target.get("blockers", []),
                            "unknown_external_result",
                        ]
                    )
                )
                run.resume_target_json = to_json(target)
                return self._state(session, run, "waiting_input", reason)
            previous = run.state
            apply_restart(session, run, json.loads(chosen.payload_json or "{}"), chosen.command_id)
            self.runtime = json.loads(run.runtime_json)
            run.state_version += 1
            run.updated_at = utc_now()
            for command in commands:
                command.status = "applied" if command.id == chosen.id else "superseded"
                command.applied_at = utc_now()
                command.response_json = to_json({"state": "queued", "node_id": run.current_node_id})
                if command.id != chosen.id:
                    self._event(
                        session,
                        "control.applied",
                        {"command_type": command.command_type, "status": command.status},
                        command_id=command.command_id,
                    )
            command_event(
                session,
                run,
                RunCommand(
                    command_id=chosen.command_id,
                    command_type="restart_stage",
                    expected_state_version=chosen.expected_state_version,
                ),
                previous,
                "applied",
            )
            return RunnerResult(RunState.QUEUED)
        if unsettled_attempts(session, run):
            from agents_ide.worker.processes import stored_processes_stopped

            # Cancellation abandons the old run without claiming success or
            # undoing effects. Its unknown attempts remain in the audit history.
            if chosen.command_type != "cancel" or not stored_processes_stopped(session, run):
                return None
        target = {"pause": "paused", "stop": "stopped", "cancel": "cancelled"}[chosen.command_type]
        if target in {"paused", "stopped"} and self.runtime.get("git") and not self.simulated:
            if checkpoint_hash is None:
                # A command arrived during the preceding probe. The next loop
                # handles it before dispatching another node.
                return None
            self.runtime["git_paused_workspace_hash"] = checkpoint_hash
        for command in commands:
            command.status = "applied" if command.id == chosen.id else "superseded"
            command.applied_at = utc_now()
            command.response_json = to_json({"state": target})
            self._event(
                session,
                "control.applied",
                {"command_type": command.command_type, "status": command.status},
                command_id=command.command_id,
            )
        execution = (
            session.get(StepExecution, run.current_execution_id)
            if run.current_execution_id
            else None
        )
        checkpoint = json.loads(run.resume_target_json or "{}")
        if chosen.command_type == "stop":
            from agents_ide.services.run_controls import reset_stopped_agent

            reset_stopped_agent(self.runtime)
        if execution and execution.status in {"running", "retry_wait", "waiting_input"}:
            execution.status = "interrupted"
            checkpoint.update(
                action="retry_attempt",
                execution_id=execution.id,
                node_id=execution.node_id,
                retry_at=self.runtime.get("retry_at"),
            )
        else:
            checkpoint.update(action="dispatch_next", node_id=self.runtime.get("next_node_id"))
        checkpoint.setdefault("blockers", [])
        run.resume_target_json = to_json(checkpoint)
        run.stop_goal = (
            "cancelled"
            if target == "cancelled"
            else "stopped"
            if target == "stopped"
            else run.stop_goal
        )
        return self._state(session, run, target)

    def _check_owned(self) -> None:
        if self.abort.is_set():
            raise AppError("queue_job_lost", "Worker остановлен", 409)
        with self.session_factory() as session:
            owned_job(session, self.run_id, self.worker_id, self.generation)

    def _call_monitored(
        self,
        fn: Callable[[], AgentResult | LLMResult],
        attempt_id: str,
        *,
        deadline_at: float | None,
        stop_event: threading.Event,
        allow_pause: bool = False,
        progress: StreamEventBuffer | None = None,
    ) -> AgentResult | LLMResult:
        import time

        from agents_ide.worker.processes import ProcessSupervisor

        done = threading.Event()
        stop = stop_event
        results: list[AgentResult | LLMResult] = []

        def invoke() -> None:
            try:
                try:
                    result = fn()
                finally:
                    if progress:
                        progress.flush()
                results.append(result)
            except AppError as exc:
                results.append(
                    LLMResult(
                        ExternalOutcome.UNKNOWN,
                        "",
                        None,
                        None,
                        error=AdapterError(
                            exc.code, exc.message, "unknown", details=exc.details or {}
                        ),
                    )
                )
            except Exception:
                results.append(
                    LLMResult(
                        ExternalOutcome.UNKNOWN,
                        "",
                        None,
                        None,
                        error=AdapterError(
                            "adapter_exception", "Адаптер не подтвердил исход", "unknown"
                        ),
                    )
                )
            finally:
                done.set()

        thread = threading.Thread(target=invoke, name="adapter-call", daemon=True)
        self._active_call = (attempt_id, thread)
        thread.start()
        stop_started: float | None = None
        last_control_poll = 0.0
        last_heartbeat = 0.0
        try:
            while not done.wait(0.05):
                if self.abort.is_set():
                    self._check_owned()
                if progress:
                    progress.flush_due()
                now = time.monotonic()
                # STOP/PAUSE need prompt reads, not a durable write and process
                # tree inspection every 250 ms. Keep those on a separate clock.
                if now - last_control_poll >= 0.25:
                    with self.session_factory() as session:
                        owned_job(session, self.run_id, self.worker_id, self.generation)
                        state = session.scalar(select(Run.state).where(Run.id == self.run_id))
                    last_control_poll = now
                    if state == "stop_requested" or (allow_pause and state == "pause_requested"):
                        stop.set()
                        stop_started = stop_started or now
                if now - last_heartbeat >= 1.0:
                    with self._write() as (session, run):
                        attempt = session.get(StepAttempt, attempt_id)
                        assert attempt is not None
                        attempt.heartbeat_at = utc_now()
                    if self.registry:
                        ProcessSupervisor(
                            self.session_factory,
                            self.registry,
                            self.run_id,
                            self.worker_id,
                            self.generation,
                        ).refresh_health()
                    last_heartbeat = now
                if stop_started is not None and now - stop_started >= INTERRUPT_SECONDS:
                    stop_deadline = stop_started + INTERRUPT_SECONDS + KILL_SECONDS
                    if self.registry:
                        ProcessSupervisor(
                            self.session_factory,
                            self.registry,
                            self.run_id,
                            self.worker_id,
                            self.generation,
                        ).stop(
                            cooperative_seconds=0,
                            kill_seconds=max(0, stop_deadline - time.monotonic()),
                        )
                    if not done.wait(max(0, stop_deadline - time.monotonic())):

                        def collect_late() -> None:
                            done.wait()
                            self._record_late_result(attempt_id, results[0])

                        threading.Thread(
                            target=collect_late, name="late-result", daemon=True
                        ).start()
                        return LLMResult(
                            ExternalOutcome.UNKNOWN,
                            "",
                            None,
                            None,
                            error=AdapterError(
                                "process_not_responding", "Остановка не подтверждена", "unknown"
                            ),
                        )
            self._check_owned()
            return results[0]
        except BaseException:
            stop.set()
            if self.registry:
                ProcessSupervisor(
                    self.session_factory,
                    self.registry,
                    self.run_id,
                    self.worker_id,
                    self.generation,
                ).stop(cooperative_seconds=0, kill_seconds=5)
            done.wait(1)
            raise

    def _record_late_result(self, attempt_id: str, result: AgentResult | LLMResult) -> None:
        """Audit a late response; never advance a graph from the adapter thread."""
        import time

        from sqlalchemy.exc import SQLAlchemyError

        late_fingerprint = None
        if self.simulated:
            from agents_ide.engine.workspace_checkpoint import fingerprint

            try:
                late_fingerprint = fingerprint(self.data_dir / "simulated" / self.run_id)
            except (AppError, OSError):
                return

        for _ in range(40):
            try:
                with self.session_factory() as session:
                    begin_write(session)
                    run = session.get(Run, self.run_id)
                    attempt = session.get(StepAttempt, attempt_id)
                    if (
                        run is None
                        or attempt is None
                        or run.worker_generation != self.generation
                        or run.current_attempt_id != attempt_id
                    ):
                        return
                    if run.state == "waiting_input" and attempt.status == "unknown":
                        error = self._normalize_result(
                            self.snapshot["dependencies"]["nodes"][run.current_node_id], result
                        )
                        artifact = artifacts.record_artifact(
                            session,
                            run.id,
                            artifacts.ArtifactPayload(
                                "late_attempt_response",
                                body={
                                    "raw_text": result.raw_text,
                                    "validated": result.validated_result,
                                    "decision": result.decision,
                                    "outcome": result.outcome.value,
                                    "validated_by_server": error is None
                                    and result.outcome == ExternalOutcome.SUCCEEDED,
                                },
                            ),
                            step_attempt_id=attempt_id,
                            step_execution_id=attempt.execution_id,
                            source_kind="simulated" if self.simulated else "engine",
                        )
                        runtime = json.loads(run.runtime_json)
                        if late_fingerprint is not None:
                            runtime["workspace_fingerprint"] = late_fingerprint
                        runtime.pop("active_call_owner", None)
                        runtime.setdefault("late_result_refs", {})[attempt_id] = artifact.id
                        reason = WaitingReason(
                            code="unknown_external_result",
                            details={"attempt_id": attempt_id, "late_result_ref": artifact.id},
                            allowed_actions=["resolve", "stop", "cancel"],
                        )
                        runtime["waiting_reason"], runtime["waiting_code"] = (
                            reason.model_dump(mode="json"),
                            reason.code,
                        )
                        run.runtime_json, run.waiting_reason_json = (
                            to_json(runtime),
                            to_json(reason.model_dump(mode="json")),
                        )
                        target = json.loads(run.resume_target_json or "{}")
                        target.update(action="reconcile", blockers=["unknown_external_result"])
                        run.resume_target_json = to_json(target)
                        attempt.finished_at = utc_now()
                        run.state_version += 1
                        run.updated_at = utc_now()
                        self._event(
                            session,
                            "attempt.late_result",
                            {"artifact_id": artifact.id, "late": True},
                            attempt_id=attempt_id,
                        )
                        session.commit()
                        return
                    if run.state in {"completed", "failed", "cancelled", "paused", "stopped"}:
                        return
            except (SQLAlchemyError, AppError, ValueError, KeyError):
                return
            time.sleep(0.05)

    def _candidate_metadata(
        self, node: dict[str, Any], candidate: dict[str, Any]
    ) -> dict[str, Any]:
        config = self.snapshot["dependencies"]["nodes"][node["id"]]
        group_id = config.get("model_group_id")
        group = self.snapshot["dependencies"].get("model_groups", {}).get(group_id, {})
        return {
            "group_id": group_id,
            "group_revision": group.get("revision"),
            "kind": "agent" if node["type"] == "AgentTask" else "llm",
            "member_id": candidate.get("id"),
            "member_index": candidate["member_index"],
            "profile_or_connection_id": candidate.get("harness_profile_id")
            or candidate.get("provider_connection_id"),
            "harness_profile_id": candidate.get("harness_profile_id"),
            "provider_connection_id": candidate.get("provider_connection_id"),
            "model_id": candidate["model_id"],
            "params": candidate.get("params", {}),
            "selection_round": self.runtime.get("selection_round", 0),
        }

    def _availability(self, candidate: dict[str, Any]) -> str | None:
        from agents_ide.domain.model_schedule import schedule_unavailability

        if not candidate.get("enabled", True):
            return "disabled"
        if reason := schedule_unavailability(candidate.get("schedule")):
            return reason
        if candidate.get("unavailable_reason"):
            return str(candidate["unavailable_reason"])
        agent = bool(candidate.get("harness_profile_id"))
        ref = candidate.get("harness_profile_id") or candidate.get("provider_connection_id")
        with self.session_factory() as session:
            resource = (
                session.get(HarnessProfile, ref) if agent else session.get(ProviderConnection, ref)
            )
            if resource is None:
                return "missing"
            if resource.archived_at is not None:
                return "archived"
            if isinstance(resource, HarnessProfile) and not self.simulated:
                from agents_ide.security.native_credentials import fingerprint

                pinned = self.snapshot["dependencies"]["harness_profiles"].get(ref, {})
                expected = pinned.get("native_catalog_fingerprint")
                if expected and expected != fingerprint(
                    resource.harness_kind, resource.executable_path
                ):
                    return "native_credentials_changed"
            if (
                candidate.get("resource_version")
                and resource.version != candidate["resource_version"]
                and not (
                    isinstance(resource, HarnessProfile)
                    and harness_configuration_matches(
                        resource, self.snapshot["dependencies"]["harness_profiles"].get(ref, {})
                    )
                )
            ):
                return "resource_changed"
            if isinstance(resource, ProviderConnection) and resource.secret_reference:
                if self.secret_store is None:
                    return "secret_unavailable"
                try:
                    self.secret_store.get(resource.secret_reference)
                except Exception:
                    return "secret_unavailable"
        return None

    def _candidate_list(self, node: dict[str, Any]) -> list[dict[str, Any]]:
        config = self.snapshot["dependencies"]["nodes"][node["id"]]
        if "candidates" in config:
            return list(config["candidates"])
        if config.get("model"):
            return [
                {
                    "id": None,
                    "member_index": 0,
                    "enabled": True,
                    "model_id": config["model"],
                    "harness_profile_id": config.get("harness_profile_id"),
                    "provider_connection_id": config.get("connection_id"),
                    "params": config.get("params", {}),
                }
            ]
        return []

    def _connection_for(
        self, node: dict[str, Any], candidate: dict[str, Any]
    ) -> dict[str, Any] | None:
        ref = candidate.get("provider_connection_id") or candidate.get("harness_profile_id")
        if not isinstance(ref, str):
            return None
        connection = self.snapshot["dependencies"].get("provider_connections", {}).get(ref)
        if not isinstance(connection, dict):
            return None
        secret_value: str | None = None
        if connection.get("secret_reference") and self.secret_store is not None:
            try:
                secret_value = self.secret_store.get(connection["secret_reference"])
            except AppError:
                raise AppError("secret_unavailable", "Pinned secret unavailable", 409) from None
        if connection.get("secret_reference") and secret_value is None:
            raise AppError("secret_unavailable", "Pinned secret unavailable", 409)
        return {
            "id": ref,
            "base_url": connection.get("base_url"),
            "protocol": connection.get("protocol"),
            "provider_kind": connection.get("provider_kind"),
            "secret_value": secret_value,
        }

    def _evidence_package(self, session: Session) -> dict[str, Any]:
        """Latest bounded context/command artifacts of the current cycle."""

        cap = 1024 * 1024
        workspace = Path(self.snapshot["workspace"]["workspace_path"])
        current_hash = (
            context_sources.workspace_hash(
                workspace, max_bytes=self.workspace_fingerprint_limit_bytes
            )
            if not self.simulated
            else None
        )
        evidence: dict[str, Any] = {
            "context": None,
            "command_reports": [],
            "omissions": [],
            "truncated": False,
            "required_failed": [],
            "required_incomplete": [],
            "workspace_hash": current_hash,
        }
        seen_context = False
        seen_commands: set[str] = set()
        rows = session.scalars(
            select(ArtifactManifest)
            .where(
                ArtifactManifest.run_id == self.run_id,
                ArtifactManifest.schema_type.in_(("context_package", "command_ledger")),
            )
            .order_by(ArtifactManifest.created_at.desc())
            .limit(500)
        )
        for row in rows:
            execution = (
                session.get(StepExecution, row.step_execution_id) if row.step_execution_id else None
            )
            if execution is None or execution.scope != self.runtime["work"].get("scope"):
                continue
            body = context_sources.artifact_body(row)
            stale = (
                row.cycle_id != self.runtime["cycle_id"]
                or current_hash is None
                or body.get("workspace_hash") != current_hash
                or bool(row.truncation_json)
            )
            if row.schema_type == "context_package":
                if seen_context:
                    continue
                seen_context = True
                if stale:
                    evidence["omissions"].append({"artifact_id": row.id, "reason": "stale_context"})
                elif evidence["context"] is None:
                    evidence["context"] = body
                    evidence["omissions"].extend(body.get("omissions", [])[:50])
                    evidence["truncated"] = evidence["truncated"] or bool(body.get("truncated"))
            else:
                for report in body.get("commands", []):
                    key = str(report.get("id"))
                    if key in seen_commands:
                        continue
                    seen_commands.add(key)
                    if report.get("required"):
                        if (
                            stale
                            or report.get("output_truncated")
                            or report.get("status") in {"unknown", "prepared"}
                        ):
                            evidence["required_incomplete"].append(key)
                        elif report.get("status") != "completed":
                            evidence["required_failed"].append(key)
                    if not stale:
                        evidence["command_reports"].append({"artifact_id": row.id, **report})
            if self.enforce_limits and len(artifacts.encode(evidence).encode()) > cap:
                evidence["context"] = None
                evidence["command_reports"] = [
                    {k: v for k, v in report.items() if k not in {"stdout", "stderr"}}
                    for report in evidence["command_reports"]
                ]
                evidence["truncated"] = True
        self._current_evidence = evidence
        return evidence

    def _server_call(
        self,
        node: dict[str, Any],
        visit: visits.VisitState,
        fn: Callable[[threading.Event, float], AgentResult | LLMResult],
        *,
        input_body: dict[str, Any],
        metadata: dict[str, Any],
        count_external: bool = False,
        allow_retry: bool = True,
    ) -> AgentResult | LLMResult | RunnerResult:
        config = self.snapshot["dependencies"]["nodes"][node["id"]]
        if self.runtime.get("retry_at") and (
            waiting := self._wait_retry(visit, self.runtime["retry_at"])
        ):
            return waiting
        retries = int(self.runtime.get("server_retries", 0))
        while True:
            if control := self._controls():
                return control
            if limit := self._limit("external_calls" if count_external else "duration"):
                return self._waiting("limit_exceeded", {"limit": limit}, visit)
            self._workspace_check()
            deadline = None
            monotonic_deadline = float("inf")
            with self._write() as (session, run):
                attempt = visits.create_attempt(session, visit)
                attempt.operation_id = new_id()
                attempt.selection_json = to_json({**metadata, "retry_index": retries})
                attempt.status = "running"
                attempt_id = attempt.id
                self._attempt_id = attempt_id
                artifact = self._artifact(session, visit, "attempt_input", input_body, attempt_id)
                attempt.request_artifact_id = artifact.id
                run.current_attempt_id = attempt_id
                if count_external:
                    self.runtime["external_calls"] += 1
                import psutil

                self.runtime["active_call_owner"] = {
                    "pid": psutil.Process().pid,
                    "create_time": psutil.Process().create_time(),
                    "attempt_id": attempt_id,
                }
                self.runtime["retry_at"] = None
                self._persist(run)
                self._event(
                    session,
                    "attempt.started",
                    {
                        **metadata,
                        "attempt_index": visit.attempt_index,
                        "operation_id": attempt.operation_id,
                        "input_artifact_id": artifact.id,
                    },
                    visit,
                    attempt_id,
                )
            stop_event = threading.Event()

            def invoke(
                stop: threading.Event = stop_event, limit: float = monotonic_deadline
            ) -> AgentResult | LLMResult:
                return fn(stop, limit)

            result = self._call_monitored(
                invoke,
                attempt_id,
                deadline_at=deadline,
                stop_event=stop_event,
            )
            self._attempt_id = None
            validation_error = self._normalize_result(config, result)
            self._save_attempt(visit, attempt_id, result, validation_error)
            if (
                result.outcome != ExternalOutcome.SUCCEEDED
                and result.no_effect
                and (control := self._controls())
            ):
                return control
            if result.outcome == ExternalOutcome.SUCCEEDED and validation_error is None:
                return result
            if metadata.get("kind") == "git_commit" and result.error:
                code = result.error.code
                if code == "limit_exceeded":
                    return self._waiting("limit_exceeded", {"limit": "max_calls"}, visit)
                if code == "git_manifest_size_limit":
                    return self._waiting(
                        "configuration_invalid",
                        {"reason": code, "message": result.error.message, **result.error.details},
                        visit,
                    )
                if code in {"external_change_detected", "git_index_dirty", "path_violation"}:
                    return self._waiting(
                        "external_change_detected",
                        {"reason": code, "message": result.error.message, **result.error.details},
                        visit,
                    )
                if self.runtime.get("git", {}).get("baseline", {}).get(
                    "signing_required"
                ) and code in {"git_failed", "git_timeout"}:
                    return self._waiting("signing_required", {"reason": code}, visit)
            if validation_error or result.outcome == ExternalOutcome.INVALID_FORMAT:
                return self._waiting(
                    "invalid_response_format",
                    {
                        "node_id": node["id"],
                        "attempt_id": attempt_id,
                        "reason": validation_error or "adapter_invalid_format",
                    },
                    visit,
                )
            if result.outcome == ExternalOutcome.PERMISSION_DENIED:
                return self._waiting(
                    "permission_required",
                    {"node_id": node["id"], "attempt_id": attempt_id},
                    visit,
                )
            safe = bool(result.no_effect and result.error and result.error.retry_safety == "safe")
            retryable = result.outcome == ExternalOutcome.RETRYABLE_FAILURE and safe and allow_retry
            if retryable and retries < node.get("max_retries", 2):
                retries += 1
                self.runtime["server_retries"] = retries
                if wait := self._retry(visit, retries):
                    return wait
                continue
            if retryable and metadata.get("kind") == "git_commit":
                return self._waiting(
                    "configuration_invalid",
                    {
                        "node_id": node["id"],
                        "error": result.error.code if result.error else "retryable_failure",
                        "reason": "retry_limit_exceeded",
                        "retries": retries,
                        "last_error": result.error.details if result.error else {},
                    },
                    visit,
                )
            if result.outcome == ExternalOutcome.CONFIRMED_FAILURE and safe:
                return self._waiting(
                    "configuration_invalid",
                    {
                        "node_id": node["id"],
                        "error": result.error.code if result.error else "confirmed_failure",
                    },
                    visit,
                )
            return self._waiting(
                "process_not_responding"
                if result.error and result.error.code == "process_not_responding"
                else "unknown_external_result",
                {
                    "node_id": node["id"],
                    "attempt_id": attempt_id,
                    "outcome": result.outcome.value,
                },
                visit,
            )

    def _command_launcher(self) -> Callable[..., command_engine.StartedProcess]:
        def launch(
            spec: command_engine.CommandSpec,
            cwd: Path,
            env: dict[str, str],
            argv: list[str],
        ) -> command_engine.StartedProcess:
            if self.registry is None:
                from agents_ide.worker.processes import ProcessRegistry

                self.registry = ProcessRegistry()
            if self.registry is not None:
                from agents_ide.worker.processes import ProcessSupervisor

                entry, child = ProcessSupervisor(
                    self.session_factory,
                    self.registry,
                    self.run_id,
                    self.worker_id,
                    self.generation,
                ).start_stdio(
                    argv,
                    cwd,
                    env,
                    role=spec.id,
                    kind="command",
                    attempt_id=self._attempt_id,
                )
                return command_engine.StartedProcess(child, group=entry.group, entry=entry)
            from agents_ide.worker.processes import ProcessGroup

            group = ProcessGroup()
            child = group.popen_stdio(argv, cwd, env, stdin=subprocess.DEVNULL)
            return command_engine.StartedProcess(child, group=group)

        return launch

    def _previous_command_reports(self, visit: visits.VisitState) -> dict[str, dict[str, Any]]:
        with self.session_factory() as session:
            rows = session.scalars(
                select(ArtifactManifest)
                .where(
                    ArtifactManifest.step_execution_id == visit.execution_id,
                    ArtifactManifest.schema_type == "command_ledger",
                )
                .order_by(ArtifactManifest.created_at.desc())
            )
            reports: dict[str, dict[str, Any]] = {}
            for row in rows:
                try:
                    body = json.loads(row.body_json or "{}")
                except ValueError:
                    continue
                parsed = body
                for item in parsed.get("commands", []) if isinstance(parsed, dict) else []:
                    if (
                        isinstance(item, dict)
                        and isinstance(item.get("id"), str)
                        and item["id"] not in reports
                    ):
                        reports[item["id"]] = item
            return reports

    def _command_node(
        self, node: dict[str, Any], visit: visits.VisitState
    ) -> AgentResult | LLMResult | RunnerResult:
        config = self.snapshot["dependencies"]["nodes"][node["id"]]
        try:
            specs = command_engine.parse_command_list(
                config.get("commands"), self.snapshot["input"]["values"]
            )
        except AppError as exc:
            return self._waiting("configuration_invalid", {"reason": exc.code}, visit)
        pinned = self.snapshot["dependencies"].get("command_programs", {}).get(node["id"], {})
        if pinned:
            specs = [replace(spec, program=pinned[spec.id]) for spec in specs]
        filter_value = config.get("command_filter")
        if (
            "command_filter" not in config
            and self.snapshot.get("setting_sources", {}).get("command_filter") != "default"
        ):
            filter_value = self.snapshot["resolved_settings"].get("command_filter")
        dynamic_filter = isinstance(filter_value, dict)
        if dynamic_filter:
            with self.session_factory() as session:
                filter_value = evaluate(ASTNode.from_json(filter_value), self._context(session)).raw
        if filter_value is not None and (
            not isinstance(filter_value, list)
            or any(not isinstance(item, str) for item in filter_value)
        ):
            return self._waiting(
                "configuration_invalid", {"reason": "invalid_command_filter"}, visit
            )
        filter_ids = filter_value if isinstance(filter_value, list) else []
        if filter_value is not None:
            known = {spec.id for spec in specs}
            unknown = sorted(set(filter_ids) - known)
            if unknown:
                return self._waiting(
                    "configuration_invalid",
                    {"reason": "unknown_command_filter", "command_ids": unknown},
                    visit,
                )
            specs = [spec for spec in specs if spec.id in set(filter_ids)]
            if dynamic_filter and any(spec.retry_safety != "safe" for spec in specs):
                return self._waiting(
                    "configuration_invalid", {"reason": "unsafe_evidence_replay"}, visit
                )
        workspace = Path(self.snapshot["workspace"]["workspace_path"])
        policy = config.get("failure_policy", "collect_all")
        if policy not in {"collect_all", "stop_on_failure"}:
            policy = "collect_all"
        launcher = self._command_launcher()

        def run(stop_event: threading.Event, deadline: float) -> LLMResult:
            result = command_engine.execute_commands(
                specs,
                workspace=workspace,
                launcher=launcher,
                failure_policy=policy,
                completed=self._previous_command_reports(visit),
                stop_event=stop_event,
                deadline_at=deadline,
                on_report=lambda report: self._command_finished(visit, report),
                on_start=lambda spec: self._command_started(visit, spec),
            )
            body = json.loads(result.raw_text or "{}")
            body["workspace_hash"] = context_sources.workspace_hash(
                workspace, max_bytes=self.workspace_fingerprint_limit_bytes
            )
            object.__setattr__(result, "raw_text", artifacts.encode(body))
            return result

        return self._server_call(
            node,
            visit,
            run,
            input_body={
                "mode": "commands",
                "commands": [spec.id for spec in specs],
                "failure_policy": policy,
                "filter": filter_ids,
            },
            metadata={"kind": "command"},
            count_external=bool(specs),
        )

    def _command_started(self, visit: visits.VisitState, spec: command_engine.CommandSpec) -> None:
        with self._write() as (session, run):
            self._artifact(
                session,
                visit,
                "command_ledger",
                {
                    "commands": [
                        {
                            "id": spec.id,
                            "status": "prepared",
                            "required": spec.required,
                            "retry_safety": spec.retry_safety,
                        }
                    ]
                },
                self._attempt_id,
            )
            self._persist(run)

    def _command_finished(
        self, visit: visits.VisitState, report: command_engine.CommandReport
    ) -> None:
        workspace = Path(self.snapshot["workspace"]["workspace_path"])
        proof = context_sources.workspace_hash(
            workspace, max_bytes=self.workspace_fingerprint_limit_bytes
        )
        if self.registry is not None:
            from agents_ide.worker.processes import ProcessSupervisor

            ProcessSupervisor(
                self.session_factory, self.registry, self.run_id, self.worker_id, self.generation
            ).refresh_health()
        with self._write() as (session, run):
            self._artifact(
                session,
                visit,
                "command_ledger",
                {
                    "commands": [report.full()],
                    "workspace_hash": proof,
                },
                self._attempt_id,
            )
            self._event(session, "command.finished", report.summary(), visit, self._attempt_id)
            self._persist(run)

    def _collect_node(
        self, node: dict[str, Any], visit: visits.VisitState
    ) -> AgentResult | LLMResult | RunnerResult:
        config = {
            "context_paths": self.snapshot["resolved_settings"].get("context_paths", []),
            **self.snapshot["dependencies"]["nodes"][node["id"]],
        }
        if isinstance(config.get("context_paths"), dict):
            with self.session_factory() as session:
                config["context_paths"] = evaluate(
                    ASTNode.from_json(config["context_paths"]), self._context(session)
                ).raw
        if config.get("mode") == "resolve_requests":
            return self._resolve_requests_node(node, visit, config)
        workspace = Path(self.snapshot["workspace"]["workspace_path"])
        base_head = self.snapshot["workspace"].get("git_head_sha")

        def run(stop_event: threading.Event, deadline: float) -> LLMResult:
            context_sources.ensure_workspace_readable(workspace)
            run_context = None
            if config.get("include_run_history"):
                from agents_ide.engine.git_commit import list_run_commits
                from agents_ide.engine.git_process import using_transport
                from agents_ide.engine.stage8 import transport

                with using_transport(transport(self, stop_event, deadline)):
                    history = list_run_commits(workspace, self.run_id)
                run_context = {"plan": self.snapshot.get("plan"), "commits": history}
            with self.session_factory() as session:
                collection = context_sources.collect_context(
                    config,
                    workspace=workspace,
                    session=session,
                    run_id=self.run_id,
                    base_head_sha=base_head,
                    cycle_id=visit.cycle_id,
                    scope=self.runtime["work"].get("scope"),
                    launcher=self._command_launcher(),
                    stop_event=stop_event,
                    deadline_at=deadline,
                    run_context=run_context,
                )
            with self._write() as (session, run_row):
                self._event(
                    session,
                    "evidence.collected",
                    {
                        "mode": "collect",
                        "files": len(collection.files),
                        "omissions": len(collection.omissions),
                        "schema_type": context_sources.CONTEXT_SCHEMA,
                    },
                    visit,
                    self._attempt_id,
                )
                self._persist(run_row)
            return LLMResult(
                ExternalOutcome.SUCCEEDED,
                artifacts.encode(collection.package),
                collection.summary,
                None,
                result_schema=context_sources.CONTEXT_SCHEMA,
            )

        return self._server_call(
            node,
            visit,
            run,
            input_body={
                "mode": "collect",
                "strategy": config.get("strategy", "truncate"),
                "sources": config.get("sources", []),
                "base_head_sha": base_head,
            },
            metadata={"kind": "collect_context"},
            count_external=False,
            allow_retry=False,
        )

    def _resolve_requests_node(
        self, node: dict[str, Any], visit: visits.VisitState, config: dict[str, Any]
    ) -> AgentResult | LLMResult | RunnerResult:
        limit = int(config.get("max_command_replays", 2))
        missing = self._latest_missing_evidence(config.get("requests_from_node_id"))
        scope = (
            str(self.runtime["work"].get("scope") or "__default__")
            + ":"
            + str(self.runtime.get("evidence_verifier", "unknown"))
        )
        returns = self.runtime.setdefault("evidence_returns", {})
        if self.enforce_limits and int(returns.get(scope, 0)) >= limit:
            return self._waiting(
                "missing_data",
                {"reason": "evidence_limit_exceeded", "scope": scope, "limit": limit},
                visit,
            )
        if not missing:
            return self._waiting("missing_data", {"reason": "no_missing_evidence"}, visit)
        commands_by_id = self._configured_commands()
        with self.session_factory() as session:
            run_id = self.run_id

            def artifact_exists(artifact_id: str) -> bool:
                row = session.get(ArtifactManifest, artifact_id)
                if row is None or row.run_id != run_id or row.cycle_id != visit.cycle_id:
                    return False
                execution = (
                    session.get(StepExecution, row.step_execution_id)
                    if row.step_execution_id
                    else None
                )
                return execution is not None and execution.scope == self.runtime["work"].get(
                    "scope"
                )

            resolved = context_sources.resolve_requests(
                config,
                missing=missing,
                artifact_exists=artifact_exists,
                commands=commands_by_id,
            )

        if resolved["denied_requests"] or not resolved["allowed_requests"]:
            with self._write() as (session, run_row):
                self._artifact(session, visit, "evidence_requests", resolved)
                self._persist(run_row)
            return self._waiting(
                "missing_data",
                {
                    "reason": "evidence_requests_denied",
                    "denied": resolved["denied_requests"][:20],
                },
                visit,
            )

        with self.session_factory() as session:
            evidence_hash = artifacts.compute_hash(
                artifacts.encode(self._evidence_package(session))
            )
        previous_hashes = self.runtime.setdefault("evidence_return_hashes", {})
        if previous_hashes.get(scope) == evidence_hash:
            return self._waiting("missing_data", {"reason": "no_new_evidence"}, visit)

        def run(stop_event: threading.Event, deadline: float) -> LLMResult:
            previous_hashes[scope] = evidence_hash
            returns[scope] = int(returns.get(scope, 0)) + 1
            with self._write() as (session, run_row):
                self._event(
                    session,
                    "evidence.collected",
                    {
                        "mode": "resolve_requests",
                        "allowed": len(resolved["allowed_requests"]),
                        "denied": len(resolved["denied_requests"]),
                    },
                    visit,
                )
                self._persist(run_row)
            return LLMResult(
                ExternalOutcome.SUCCEEDED,
                artifacts.encode(resolved),
                resolved,
                None,
                result_schema="evidence_requests",
            )

        outcome = self._server_call(
            node,
            visit,
            run,
            input_body={"mode": "resolve_requests", "missing": missing},
            metadata={"kind": "resolve_requests"},
            count_external=False,
            allow_retry=False,
        )
        if isinstance(outcome, RunnerResult):
            return outcome
        return outcome

    def _latest_missing_evidence(self, source_node: str | None = None) -> list[dict[str, Any]]:
        scope = self.runtime["work"].get("scope")
        with self.session_factory() as session:
            rows = session.scalars(
                select(StepExecution)
                .where(
                    StepExecution.run_id == self.run_id,
                    StepExecution.cycle_id.in_(
                        [self.runtime["cycle_id"], self.runtime["cycle_id"] - 1]
                        if source_node
                        else [self.runtime["cycle_id"]]
                    ),
                    StepExecution.status == "succeeded",
                    StepExecution.id.not_in(self.runtime.get("invalidated_executions", [])),
                )
                .order_by(StepExecution.finished_at.desc())
            )
            for row in rows:
                if source_node and row.node_id != source_node:
                    continue
                if scope is not None and row.scope != scope:
                    continue
                try:
                    body = json.loads(row.validated_result_json or "{}")
                except ValueError:
                    continue
                if isinstance(body, dict) and isinstance(body.get("missing_evidence"), list):
                    self.runtime["evidence_verifier"] = row.node_id
                    return [
                        dict(item) for item in body["missing_evidence"] if isinstance(item, dict)
                    ]
        return []

    def _configured_commands(self) -> dict[str, command_engine.CommandSpec]:
        result: dict[str, command_engine.CommandSpec] = {}
        inputs = self.snapshot["input"]["values"]
        for node in self.nodes.values():
            if node.get("type") != "Command":
                continue
            config = self.snapshot["dependencies"]["nodes"].get(node["id"], {})
            try:
                for spec in command_engine.parse_command_list(config.get("commands"), inputs):
                    result.setdefault(spec.id, spec)
            except AppError:
                continue
        return result

    def _git_commit_node(
        self, node: dict[str, Any], visit: visits.VisitState
    ) -> AgentResult | LLMResult | RunnerResult:
        from agents_ide.engine.stage8 import git_commit_node

        return git_commit_node(self, node, visit)

    def _plan_control_node(
        self, node: dict[str, Any], visit: visits.VisitState
    ) -> LLMResult | RunnerResult:
        from agents_ide.engine.stage8 import plan_control_node

        return plan_control_node(self, node, visit)

    def _external(
        self, node: dict[str, Any], visit: visits.VisitState, adapter: AgentAdapter | LLMAdapter
    ) -> AgentResult | LLMResult | RunnerResult:
        while True:
            self._refresh_group(node)
            config = self._node_config(node["id"])
            if reason := config.get("group_unavailable_reason"):
                return self._waiting(
                    "model_unavailable", {"node_id": node["id"], "reason": reason}, visit
                )
            if reason := self.runtime.get("agent_continuation", {}).get("unavailable_reason"):
                return self._waiting("session_resume_unavailable", {"reason": reason}, visit)
            try:
                return self._external_selected(node, visit, adapter)
            except _GroupConfigurationChanged:
                continue

    def _refresh_group(self, node: dict[str, Any]) -> bool:
        from agents_ide.services.live_groups import (
            candidate_identity,
            refresh_groups,
            save_group_dependencies,
        )

        old = self.snapshot["dependencies"]
        config = old["nodes"][node["id"]]
        if not config.get("model_group_id"):
            return False
        with self._write() as (session, run):
            fresh = refresh_groups(session, self.snapshot, node["id"])
            if fresh == old:
                return False
            candidates = fresh["nodes"][node["id"]].get("candidates", [])
            old_candidates = config.get("candidates", [])
            index = self.runtime.get("candidate_index")
            previous: dict[str, Any] = next(
                (c for c in old_candidates if c["member_index"] == index), {}
            )
            continuation = self.runtime.get("agent_continuation")
            if continuation:
                selection = continuation.setdefault("selection", previous)
                match = next(
                    (
                        c
                        for c in candidates
                        if candidate_identity(c) == candidate_identity(selection)
                    ),
                    None,
                )
                if match is None or not match.get("enabled", True):
                    continuation["unavailable_reason"] = "group_member_removed_or_disabled"
                else:
                    continuation.pop("unavailable_reason", None)
                    continuation["member_index"] = match["member_index"]
                    self.runtime["next_candidate_index"] = match["member_index"]
                    self.runtime["candidate_index"] = match["member_index"]
            else:

                def lineup(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
                    return [
                        {k: v for k, v in c.items() if k not in {"resource_version", "revision"}}
                        for c in items
                    ]

                if lineup(candidates) != lineup(old_candidates):
                    match = next(
                        (
                            c
                            for c in candidates
                            if candidate_identity(c) == candidate_identity(previous)
                        ),
                        None,
                    )
                    advanced = (
                        isinstance(index, int)
                        and self.runtime.get("next_candidate_index", 0) > index
                    )
                    self.runtime["next_candidate_index"] = (
                        match["member_index"] + 1 if advanced and match else 0
                    )
                    self.runtime["candidate_index"] = None
                    self.runtime["candidate_retries"] = 0
                    self.runtime["retry_at"] = None
                    self.runtime["selection_round"] = self.runtime.get("selection_round", 0) + 1
            self.snapshot["dependencies"] = fresh
            save_group_dependencies(self.runtime, fresh)
            self._persist(run)
        return True

    def _external_selected(
        self, node: dict[str, Any], visit: visits.VisitState, adapter: AgentAdapter | LLMAdapter
    ) -> AgentResult | LLMResult | RunnerResult:
        config = self._node_config(node["id"])
        mode = self.runtime["work"]["mode"]
        template = config.get(
            "prompt_repair"
            if mode == "repair"
            else "prompt_next_item"
            if mode == "next_item"
            else "prompt"
        ) or config.get("prompt", "")
        with self.session_factory() as session:
            prompt = substitute(template, self._context(session), strict=True)
            feedback = self.runtime.get("stage_review_feedback", {})
            if (
                node["type"] == "AgentTask"
                and feedback.get("node_id") == node["id"]
                and feedback.get("visit_index") == visit.visit_index
                and feedback.get("cycle_id") == visit.cycle_id
            ):
                from agents_ide.services.run_review import review_prompt

                prompt += review_prompt(
                    session, self.run_id, feedback["notes"], verify=not visit.attempt_index
                )
        task_prompt = prompt
        continuation = self.runtime.get("agent_continuation", {})
        if continuation.get("execution_id") != visit.execution_id:
            continuation = {}
        if continuation:
            prompt = (
                "Continue the interrupted task in this session from where you stopped. "
                "Use the existing conversation, tool results and current workspace to determine "
                "what remains. Do not repeat completed actions. Verify any interrupted tool's "
                "effects before retrying it. Follow the original task and its output requirements."
            )
        previous: dict[str, Any] | None = None
        diagnostics: list[dict[str, Any]] = list(self.runtime.get("candidate_history", []))
        saved_handoff = self.runtime.get("agent_handoff") or {}
        if diagnostics and (
            saved_handoff.get("execution_id") == visit.execution_id
            or (
                node["type"] == "LLMRequest"
                and diagnostics[-1]["member_index"] < self.runtime.get("next_candidate_index", 0)
            )
        ):
            previous = diagnostics[-1]
        if self.runtime.get("retry_at") and (
            waiting := self._wait_retry(visit, self.runtime["retry_at"])
        ):
            return waiting
        for candidate in self._candidate_list(node):
            if self._refresh_group(node):
                raise _GroupConfigurationChanged
            if continuation and candidate["member_index"] != continuation["member_index"]:
                continue
            if not continuation and candidate["member_index"] < self.runtime.get(
                "next_candidate_index", 0
            ):
                continue
            metadata = self._candidate_metadata(node, candidate)
            reason = self._availability(candidate)
            if reason and continuation:
                return self._waiting("session_resume_unavailable", {"reason": reason}, visit)
            if reason:
                diagnostics.append({**metadata, "reason": reason})
                with self._write() as (session, run):
                    self.runtime["candidate_history"].append(diagnostics[-1])
                    self.runtime["next_candidate_index"] = candidate["member_index"] + 1
                    self._event(session, "model_group.candidate_skipped", diagnostics[-1], visit)
                    self._persist(run)
                continue
            with self._write() as (session, run):
                if self.runtime.get("candidate_index") != candidate["member_index"]:
                    self.runtime["candidate_retries"] = 0
                self.runtime["candidate_index"] = candidate["member_index"]
                self.runtime["next_candidate_index"] = candidate["member_index"]
                if previous:
                    self._event(
                        session,
                        "model_group.candidate_switched",
                        {
                            **metadata,
                            "previous_member_id": previous["member_id"],
                            "reason": previous["reason"],
                            "history_length": len(self.runtime["candidate_history"]),
                        },
                        visit,
                    )
                self._event(
                    session,
                    "model_group.candidate_selected",
                    {**metadata, "reason": "first_available" if previous is None else "fallback"},
                    visit,
                )
                self._persist(run)
            retries = self.runtime.get("candidate_retries", 0)
            while True:
                if self._refresh_group(node):
                    raise _GroupConfigurationChanged
                control = self._controls()
                if control:
                    return control
                if limit := self._limit("external_calls"):
                    return self._waiting("limit_exceeded", {"limit": limit}, visit)
                self._workspace_check()
                with self.session_factory() as evidence_session:
                    evidence_package = self._evidence_package(evidence_session)
                evidence_hash = artifacts.compute_hash(artifacts.encode(evidence_package))
                if self.runtime.get("logical_evidence_hash") not in (None, evidence_hash):
                    return self._waiting(
                        "external_change_detected",
                        {"reason": "evidence_changed_between_candidates"},
                        visit,
                    )
                self.runtime["logical_evidence_hash"] = evidence_hash
                reason = self._availability(candidate)
                if reason and continuation:
                    return self._waiting("session_resume_unavailable", {"reason": reason}, visit)
                if reason:
                    diagnostics.append({**metadata, "reason": reason})
                    with self._write() as (session, run):
                        self.runtime["candidate_history"].append(diagnostics[-1])
                        self.runtime["next_candidate_index"] = candidate["member_index"] + 1
                        self._event(
                            session, "model_group.candidate_skipped", diagnostics[-1], visit
                        )
                        self._persist(run)
                    break
                try:
                    connection = (
                        self._connection_for(node, candidate) if not self.simulated else None
                    )
                except AppError:
                    if continuation:
                        return self._waiting(
                            "session_resume_unavailable", {"reason": "secret_unavailable"}, visit
                        )
                    diagnostics.append({**metadata, "reason": "secret_unavailable"})
                    with self._write() as (session, run):
                        self.runtime["candidate_history"].append(diagnostics[-1])
                        self.runtime["next_candidate_index"] = candidate["member_index"] + 1
                        self._persist(run)
                    break
                with self._write() as (session, run):
                    if group_id := config.get("model_group_id"):
                        from agents_ide.persistence.models import ModelGroup

                        group = session.get(ModelGroup, group_id)
                        if (
                            group is None
                            or group.archived_at is not None
                            or group.revision != metadata["group_revision"]
                        ):
                            raise _GroupConfigurationChanged
                    attempt = visits.create_attempt(session, visit)
                    attempt_id = attempt.id
                    attempt.operation_id = new_id()
                    attempt.selection_json = to_json(
                        {
                            **metadata,
                            "reason": "retry" if retries else "fallback" if previous else "initial",
                            "retry_index": retries,
                        }
                    )
                    attempt.status = "running"
                    context_package = {
                        "__node_id__": node["id"],
                        "input": self.snapshot["input"],
                        "work": json.loads(to_json(self.runtime["work"])),
                        "resolution_artifact_ids": self.runtime.get("resolution_artifact_ids", []),
                        "evidence": evidence_package,
                        "plan": self.snapshot.get("plan"),
                    }
                    handoff = self.runtime.get("agent_handoff") or {}
                    if handoff.get("execution_id") != visit.execution_id:
                        handoff = {}
                    attempt_prompt = prompt
                    if handoff:
                        context_package["agent_handoff"] = handoff
                        attempt_prompt = (
                            "Continue this task from the previous agent's stopping point. "
                            "Its process has stopped, but its workspace changes remain. "
                            "Inspect the current files and the handoff context before acting. "
                            "Preserve completed work; verify effects before repeating any tool "
                            "action. Complete only the remaining work and follow the original "
                            "output requirements.\n\nOriginal task:\n"
                            + (handoff.get("original_prompt") or task_prompt)
                        )
                    artifact = self._artifact(
                        session,
                        visit,
                        "attempt_input",
                        {
                            "prompt": attempt_prompt,
                            "inputs": self.snapshot["input"],
                            "context": context_package,
                            "candidate": metadata,
                            "visit_index": visit.visit_index,
                        },
                        attempt_id,
                    )
                    attempt.request_artifact_id = artifact.id
                    run.current_attempt_id = attempt_id
                    self.runtime["external_calls"] += 1
                    import psutil

                    self.runtime["active_call_owner"] = {
                        "pid": psutil.Process().pid,
                        "create_time": psutil.Process().create_time(),
                        "attempt_id": attempt_id,
                    }
                    self.runtime["retry_at"] = None
                    if node["type"] == "AgentTask":
                        profile = (
                            self.snapshot.get("dependencies", {})
                            .get("harness_profiles", {})
                            .get(candidate.get("harness_profile_id") or "", {})
                        )
                        raw_kind = (
                            profile.get("harness_kind") if isinstance(profile, dict) else None
                        ) or (
                            candidate.get("harness_kind") if isinstance(candidate, dict) else None
                        )
                        harness_kind = (
                            raw_kind
                            if isinstance(raw_kind, str) and raw_kind
                            else ("fake" if self.simulated else "unknown")
                        )
                        capabilities = {
                            "simulated": self.simulated,
                            "network": not self.simulated,
                            "harness_kind": harness_kind,
                        }
                        if isinstance(profile, dict) and profile.get("server_version"):
                            capabilities["server_version"] = profile["server_version"]
                        session.add(
                            AgentSession(
                                id=new_id(),
                                attempt_id=attempt_id,
                                harness_kind=harness_kind,
                                role=config.get("role", ""),
                                capabilities_json=to_json(capabilities),
                                started_at=utc_now(),
                            )
                        )
                    self._persist(run)
                    self._event(
                        session,
                        "attempt.started",
                        {
                            **metadata,
                            "attempt_index": visit.attempt_index,
                            "operation_id": attempt.operation_id,
                            "input_artifact_id": artifact.id,
                        },
                        visit,
                        attempt_id,
                    )
                self._attempt_id = attempt_id
                request: AgentAdapterRequest | LLMAdapterRequest

                def persist_progress(
                    batch: ProgressBatch,
                    _attempt_id: str = attempt_id,
                    _candidate: dict[str, Any] = candidate,
                ) -> None:
                    allowed = {
                        "agent.input_requested",
                        "agent.input_closed",
                        "agent.user_message_status",
                        "attempt.text_delta",
                        "attempt.progress",
                        "agent.session_created",
                        "agent.session_resumed",
                        "agent.session_invalidated",
                        "agent.tool_call",
                        "agent.permission_requested",
                        "agent.permission_resolved",
                        "agent.session_aborted",
                        "agent.native_event",
                        "agent.turn_started",
                        "agent.output_delta",
                        "agent.plan_updated",
                        "budget.updated",
                    }
                    if any(type_ not in allowed for type_, _ in batch):
                        raise ValueError("Adapter cannot emit state transitions")
                    with self._write() as (progress_session, progress_run):
                        attempt_row = progress_session.get(StepAttempt, _attempt_id)
                        late = (
                            progress_run.current_attempt_id != _attempt_id
                            or attempt_row is None
                            or attempt_row.status != "running"
                            or progress_run.state == "stop_requested"
                        )
                        agent_sessions = list(
                            progress_session.scalars(
                                select(AgentSession).where(AgentSession.attempt_id == _attempt_id)
                            )
                        )
                        for type_, payload in batch:
                            context_tokens = payload.get("context_tokens")
                            if (
                                type_ == "budget.updated"
                                and not late
                                and type(context_tokens) is int
                                and context_tokens >= 0
                            ):
                                context_usage = self.runtime.setdefault("agent_context_usage", {})
                                context_usage[visit.node_id] = {
                                    "attempt_id": _attempt_id,
                                    "tokens": context_tokens,
                                }
                            if type_ == "agent.user_message_status":
                                from agents_ide.services.run_messages import finish_message

                                finish_message(progress_session, progress_run, _attempt_id, payload)
                                continue
                            for agent_session in agent_sessions:
                                from agents_ide.adapters.activity import is_progress

                                if not late and is_progress(type_, payload):
                                    agent_session.last_external_event_at = utc_now()
                                if payload.get("session_id") and not late:
                                    agent_session.external_session_id = payload["session_id"]
                                if (
                                    type_ == "agent.turn_started"
                                    and payload.get("turn_id")
                                    and not late
                                ):
                                    agent_session.external_turn_id = payload["turn_id"]
                                if (
                                    payload.get("message_id")
                                    and payload.get("role") == "assistant"
                                    and not late
                                ):
                                    agent_session.external_turn_id = payload["message_id"]
                                if (
                                    type_ in {"agent.session_created", "agent.session_resumed"}
                                    and not late
                                ):
                                    agent_session.resume_count = payload.get("resume_count", 0)
                                    caps = json.loads(agent_session.capabilities_json)
                                    caps.update(
                                        server_version=payload.get("server_version"),
                                        permission_mode=payload.get("permission_mode", "no_tools"),
                                    )
                                    agent_session.capabilities_json = to_json(caps)
                                    key = self._agent_session_key(
                                        _candidate, str(config.get("role", ""))
                                    )
                                    previous_session = self.runtime.setdefault(
                                        "native_sessions", {}
                                    ).get(key, {})
                                    self.runtime["native_sessions"][key] = {
                                        "session_id": payload["session_id"],
                                        "server_version": payload.get("server_version"),
                                        "resume_count": previous_session.get("resume_count", 0) + 1
                                        if type_ == "agent.session_resumed"
                                        else 0,
                                    }
                                    agent_session.resume_count = self.runtime["native_sessions"][
                                        key
                                    ]["resume_count"]
                                    agent_session.cwd_identity_dev = self.snapshot["workspace"][
                                        "identity_dev"
                                    ]
                                    agent_session.cwd_identity_ino = self.snapshot["workspace"][
                                        "identity_ino"
                                    ]
                                if type_ == "agent.session_invalidated" and not late:
                                    key = self._agent_session_key(
                                        _candidate, str(config.get("role", ""))
                                    )
                                    self.runtime.setdefault("native_sessions", {}).pop(key, None)
                            if type_ == "attempt.progress" and payload.get("activity") is True:
                                # Keep only the timestamp for suppressed tool telemetry.
                                continue
                            self._event(
                                progress_session,
                                type_,
                                {**payload, "late": late},
                                visit,
                                _attempt_id,
                            )
                        for process in progress_session.scalars(
                            select(ProcessSupervision).where(
                                ProcessSupervision.step_attempt_id == _attempt_id
                            )
                        ):
                            process.last_external_event_at = utc_now()
                        self._persist(progress_run)

                progress = StreamEventBuffer(persist_progress, record_tool_history=False)

                common = {
                    "role": str(config.get("role", "")),
                    "model_id": str(candidate["model_id"]),
                    "prompt": attempt_prompt,
                    "context_package": context_package,
                    "params": candidate.get("params", {}),
                    "attempt_index": visit.attempt_index,
                    "visit_index": visit.visit_index,
                    "emit_event": progress.emit,
                    "stop_event": threading.Event(),
                    "check_owned": self._check_owned,
                    "deadline_at": None,
                }
                transferred: dict[str, Any] = {}
                if node["type"] == "AgentTask":

                    def receive_message(_attempt_id: str = attempt_id) -> dict[str, Any] | None:
                        from agents_ide.services.run_messages import claim_message

                        with self._write() as (message_session, message_run):
                            return claim_message(message_session, message_run, _attempt_id)

                    request = AgentAdapterRequest(
                        **common,
                        receive_message=receive_message,
                        record_tool_history=False,
                        workspace_path=str(self.data_dir / "simulated" / self.run_id)
                        if self.simulated
                        else self.snapshot["workspace"]["workspace_path"],
                        capabilities={
                            "source": "simulated" if self.simulated else "engine",
                            "network": not self.simulated,
                            "response_format": config.get("response_format", "text"),
                            **(
                                {"output_schema": config["output_schema"]}
                                if isinstance(config.get("output_schema"), dict)
                                else {}
                            ),
                        },
                    )
                    key = self._agent_session_key(candidate, str(config.get("role", "")))
                    native = self.runtime.get("native_sessions", {}).get(key, {})
                    transferred = handoff.get("native_session", {})
                    if transferred.get("harness_profile_id") != candidate.get("harness_profile_id"):
                        transferred = {}
                    request = replace(
                        request,
                        resume_session_id=continuation.get("session_id")
                        if continuation
                        else transferred.get("session_id")
                        if handoff
                        else native.get("session_id"),
                        resume_required=bool(continuation),
                    )
                    with self._write() as (session, run):
                        self.runtime["current_agent_session"] = {
                            "execution_id": visit.execution_id,
                            "session_key": key,
                            "member_index": candidate["member_index"],
                        }
                        self._persist(run)
                    bound_adapter: AgentAdapter | LLMAdapter = adapter
                else:
                    request = LLMAdapterRequest(
                        **common,
                        response_format=config.get("response_format", "text"),
                        output_schema=config.get("output_schema"),
                        connection=connection,
                    )
                    bound_adapter = adapter

                def invoke_adapter(
                    _adapter: AgentAdapter | LLMAdapter = bound_adapter,
                    _request: AgentAdapterRequest | LLMAdapterRequest = request,
                    _candidate: dict[str, Any] = candidate,
                    _continuation: dict[str, Any] = continuation,
                    _transferred: dict[str, Any] = transferred,
                ) -> AgentResult | LLMResult:
                    if (
                        type(_adapter) is AgentAdapter
                        and isinstance(_request, AgentAdapterRequest)
                        and not self.simulated
                    ):
                        try:
                            _adapter = self._agent_adapter_for(_candidate, _request)
                            key = self._agent_session_key(_candidate, _request.role)
                            native = self.runtime.get("native_sessions", {}).get(key, {})
                            expected_version = (
                                _continuation.get("server_version")
                                if _request.resume_required
                                else _transferred.get("server_version")
                                if _transferred
                                else native.get("server_version")
                            )
                            adapter_version = getattr(_adapter, "server_version", None)
                            if adapter_version is None:
                                adapter_runtime = getattr(_adapter, "runtime", None)
                                adapter_version = getattr(adapter_runtime, "server_version", None)
                            if expected_version != adapter_version:
                                if _request.resume_required:
                                    return AgentResult(
                                        ExternalOutcome.UNAVAILABLE,
                                        "",
                                        None,
                                        None,
                                        error=AdapterError(
                                            "session_resume_unavailable",
                                            "Harness version changed or saved session unavailable",
                                            "safe",
                                        ),
                                        no_effect=True,
                                    )
                                _request = replace(_request, resume_session_id=None)
                        except AppError as exc:
                            return AgentResult(
                                ExternalOutcome.CONFIRMED_FAILURE,
                                "",
                                None,
                                None,
                                error=AdapterError(
                                    "configuration_invalid",
                                    exc.message,
                                    "safe",
                                    {
                                        "reason": "harness_adapter_unimplemented"
                                        if exc.message == "harness_adapter_unimplemented"
                                        else exc.code
                                    },
                                ),
                                no_effect=True,
                            )
                    return call_adapter(_adapter, _request)

                try:
                    result = self._call_monitored(
                        invoke_adapter,
                        attempt_id,
                        deadline_at=request.deadline_at,
                        stop_event=cast(threading.Event, request.stop_event),
                        allow_pause=node["type"] == "AgentTask",
                        progress=progress,
                    )
                finally:
                    progress.close()
                can_fallback = (
                    isinstance(result, LLMResult)
                    and result.can_fallback
                    and bool(config.get("model_group_id"))
                )
                if can_fallback:
                    result = replace(result, outcome=ExternalOutcome.UNAVAILABLE)
                can_handoff = (
                    isinstance(result, AgentResult)
                    and result.outcome == ExternalOutcome.UNAVAILABLE
                    and result.can_handoff
                )
                if can_handoff:
                    # Confirm the previous process tree is stopped before making
                    # a durable handoff eligible for dispatch or crash recovery.
                    self._close_harness_live()
                if self.simulated:
                    from agents_ide.engine.workspace_checkpoint import fingerprint

                    self.runtime["workspace_fingerprint"] = fingerprint(
                        self.data_dir / "simulated" / self.run_id
                    )
                validation_error = self._normalize_result(config, result)
                self._save_attempt(visit, attempt_id, result, validation_error)
                if result.outcome != ExternalOutcome.SUCCEEDED and (control := self._controls()):
                    return control
                if result.outcome == ExternalOutcome.SUCCEEDED and validation_error is None:
                    return result
                if continuation and result.no_effect and not can_handoff:
                    return self._waiting(
                        "session_resume_unavailable",
                        {"reason": result.error.code if result.error else "unavailable"},
                        visit,
                    )
                if validation_error or result.outcome == ExternalOutcome.INVALID_FORMAT:
                    return self._waiting(
                        "invalid_response_format",
                        {
                            "node_id": node["id"],
                            "attempt_id": attempt_id,
                            "reason": validation_error
                            or (result.error.code if result.error else "adapter_invalid_format"),
                        },
                        visit,
                    )
                if result.outcome == ExternalOutcome.PERMISSION_DENIED:
                    return self._waiting(
                        "permission_required",
                        {"node_id": node["id"], "attempt_id": attempt_id},
                        visit,
                    )
                safe = bool(
                    result.no_effect and result.error and result.error.retry_safety == "safe"
                )
                if result.outcome == ExternalOutcome.RETRYABLE_FAILURE and safe:
                    if retries < node.get("max_retries", 2):
                        retries += 1
                        wait = self._retry(visit, retries)
                        if wait:
                            return wait
                        continue
                    reason = "retries_exhausted"
                elif result.outcome == ExternalOutcome.UNAVAILABLE and (
                    safe or can_handoff or can_fallback
                ):
                    reason = result.error.code if result.error else "unavailable"
                    if can_handoff:
                        continuation = {}
                        prompt = task_prompt
                elif result.outcome == ExternalOutcome.CONFIRMED_FAILURE and safe:
                    if result.error and result.error.code != "configuration_invalid":
                        with self._write() as (session, run):
                            execution = session.get(StepExecution, visit.execution_id)
                            assert execution is not None
                            execution.status, execution.finished_at = "failed", utc_now()
                            self._event(
                                session,
                                "error.technical",
                                {
                                    "code": result.error.code,
                                    "retry_safety": "safe",
                                    "outcome": result.outcome.value,
                                    "details": result.error.details,
                                },
                                visit,
                                attempt_id,
                            )
                            return self._state(session, run, "failed")
                    return self._waiting(
                        "configuration_invalid",
                        {
                            "node_id": node["id"],
                            "error": result.error.code if result.error else "confirmed_failure",
                            "message": result.error.message
                            if result.error
                            else "Ошибка конфигурации",
                            "reason": result.error.details.get("reason", result.error.code)
                            if result.error
                            else "confirmed_failure",
                        },
                        visit,
                    )
                else:
                    return self._waiting(
                        "process_not_responding"
                        if result.error and result.error.code == "process_not_responding"
                        else "unknown_external_result",
                        {
                            "node_id": node["id"],
                            "attempt_id": attempt_id,
                            "outcome": result.outcome.value,
                            "reason": result.error.code if result.error else "unknown",
                            "details": result.error.details if result.error else {},
                        },
                        visit,
                    )
                previous = {**metadata, "reason": reason}
                diagnostics.append(previous)
                with self._write() as (session, run):
                    if not can_handoff and not can_fallback:
                        self.runtime["candidate_history"].append(previous)
                    self.runtime["next_candidate_index"] = candidate["member_index"] + 1
                    self._persist(run)
                break
        grouped = bool(config.get("model_group_id"))
        if grouped:
            with self._write() as (session, run):
                artifact = self._artifact(session, visit, "candidate_diagnostics", diagnostics)
                group = self.snapshot["dependencies"]["model_groups"][config["model_group_id"]]
                self._event(
                    session,
                    "model_group.exhausted",
                    {
                        "group_id": group["id"],
                        "group_revision": group["revision"],
                        "kind": group["kind"],
                        "history_length": len(self.runtime["candidate_history"]),
                        "diagnostics_ref": artifact.id,
                    },
                    visit,
                )
                self._persist(run)
        return self._waiting(
            "model_group_exhausted" if grouped else "model_unavailable",
            {"node_id": node["id"], "candidates": diagnostics},
            visit,
        )

    def _retry(self, visit: visits.VisitState, retries: int) -> RunnerResult | None:
        retry_at = self.runtime.get("retry_at")
        if not isinstance(retry_at, (int, float)):
            delay = min(0.25 * 2 ** (retries - 1), 5)
            retry_at = utc_now() + delay + random.uniform(0, delay * 0.1)
            self.runtime["retry_at"] = retry_at
        with self._write() as (session, run):
            execution = session.get(StepExecution, visit.execution_id)
            assert execution is not None
            execution.status = "retry_wait"
            run.resume_target_json = to_json(
                {
                    "action": "retry_attempt",
                    "execution_id": visit.execution_id,
                    "node_id": visit.node_id,
                    "retry_at": retry_at,
                    "candidate_index": self.runtime["candidate_index"],
                }
            )
            self._event(
                session,
                "attempt.retry_scheduled",
                {"retry_at": retry_at, "retry_index": retries},
                visit,
            )
            self._state(session, run, "retry_wait")
        return self._wait_retry(visit, retry_at)

    def _wait_retry(self, visit: visits.VisitState, retry_at: float) -> RunnerResult | None:
        while utc_now() < retry_at:
            if control := self._controls():
                return control
            if limit := self._limit("external_calls"):
                return self._waiting("limit_exceeded", {"limit": limit}, visit)
            self.abort.wait(min(0.05, max(0, retry_at - utc_now())))
        with self._write() as (session, run):
            execution = session.get(StepExecution, visit.execution_id)
            assert execution is not None
            execution.status = "running"
            self._state(session, run, "running")
        return None

    def _normalize_result(
        self, config: dict[str, Any], result: AgentResult | LLMResult
    ) -> str | None:
        if result.outcome != ExternalOutcome.SUCCEEDED:
            return None
        if (
            self.enforce_limits
            and len(result.raw_text.encode("utf-8")) > artifacts.MAX_ARTIFACT_BYTES
        ):
            return "response_too_large"
        body = result.validated_result
        if config.get("response_format") == "json" or config.get("output_schema"):
            try:
                from agents_ide.engine.json_response import parse_json_response

                processing = config.get("json_processing", {})
                body = parse_json_response(
                    result.raw_text,
                    strip_thinking_tags=processing.get("strip_thinking_tags", False),
                    extract_json=processing.get("extract_json", False),
                )
                if config.get("output_schema") and not Draft202012Validator(
                    config["output_schema"]
                ).is_valid(body):
                    return "schema_mismatch"
                if not isinstance(body, dict):
                    return "object_required"
            except (ValueError, RecursionError):
                return "invalid_json"
        if isinstance(body, dict) and "missing_evidence" in body:
            invalid = self._missing_evidence_error(body["missing_evidence"])
            if invalid:
                return invalid
        if config.get("plan_check"):
            from agents_ide.engine.plan_control import validate_item_results

            ids = (
                self.runtime["work"].get("plan_item_ids", [])
                if config["plan_check"] == "all"
                else [self.runtime["work"].get("current_plan_item_id")]
            )
            try:
                items = validate_item_results(
                    body.get("item_results") if isinstance(body, dict) else None, ids
                )
                with self.session_factory() as session:
                    for item in items:
                        for evidence_id in item.get("evidence_ids", []):
                            artifact = session.get(ArtifactManifest, evidence_id)
                            if artifact is None or artifact.run_id != self.run_id:
                                return "plan_evidence_invalid"
            except (AppError, TypeError):
                return "plan_item_results_invalid"
            body = {
                **(body or {}),
                "verdict": "failed"
                if any(i["verdict"] == "failed" for i in items)
                else "inconclusive"
                if any(i["verdict"] != "passed" for i in items)
                else "passed",
            }
        verdict = (
            body.get("verdict", result.decision) if isinstance(body, dict) else result.decision
        )
        if verdict is not None and (
            not isinstance(verdict, str)
            or verdict not in {"passed", "failed", "inconclusive", "unknown"}
        ):
            return "invalid_verdict"
        try:
            if (
                self.enforce_limits
                and len(artifacts.encode(body).encode("utf-8")) > artifacts.MAX_ARTIFACT_BYTES
            ):
                return "response_too_large"
        except (ValueError, TypeError, RecursionError):
            return "invalid_result"
        if verdict == "passed" and config.get("prompt"):
            evidence = self._current_evidence
            if (
                not self.simulated
                and evidence.get("workspace_hash")
                and context_sources.workspace_hash(
                    Path(self.snapshot["workspace"]["workspace_path"]),
                    max_bytes=self.workspace_fingerprint_limit_bytes,
                )
                != evidence["workspace_hash"]
            ):
                evidence.setdefault("omissions", []).append(
                    {"reason": "changed_during_verification"}
                )
            override = (
                "failed"
                if evidence.get("required_failed")
                else "inconclusive"
                if (
                    evidence.get("required_incomplete")
                    or evidence.get("truncated")
                    or evidence.get("omissions")
                )
                else None
            )
            if override:
                body = {
                    **(body or {}),
                    "model_verdict": verdict,
                    "verdict": override,
                    "server_evidence": {
                        key: evidence.get(key)
                        for key in ("required_failed", "required_incomplete", "omissions")
                    },
                }
                verdict = override
                if config.get("plan_check"):
                    body["item_results"] = [
                        {**i, "verdict": override if i["verdict"] == "passed" else i["verdict"]}
                        for i in body["item_results"]
                    ]
        # Result envelopes are frozen: only the server-created normalized copy is persisted.
        object.__setattr__(result, "validated_result", artifacts.sanitize(body))
        object.__setattr__(result, "decision", verdict)
        return None

    @staticmethod
    def _missing_evidence_error(value: Any) -> str | None:
        if not isinstance(value, list) or len(value) > 50:
            return "invalid_missing_evidence"
        for item in value:
            if not isinstance(item, dict):
                return "invalid_missing_evidence"
            kind = item.get("kind")
            reason = item.get("reason")
            if kind not in {"file", "artifact", "command_report"}:
                return "invalid_missing_evidence"
            if not isinstance(reason, str) or not reason:
                return "invalid_missing_evidence"
            key = {"file": "path", "artifact": "artifact_id", "command_report": "command_id"}[kind]
            if not isinstance(item.get(key), str) or not item[key]:
                return "invalid_missing_evidence"
        return None

    def _artifact(
        self,
        session: Session,
        visit: visits.VisitState,
        kind: str,
        body: Any,
        attempt_id: str | None = None,
    ) -> Any:
        package = body
        if kind == "context_package" and isinstance(body, dict):
            try:
                package = json.loads(body.get("raw_text", "{}"))
            except ValueError:
                package = {}
        context = package if kind == "context_package" and isinstance(package, dict) else {}
        manifest = artifacts.record_artifact(
            session,
            self.run_id,
            artifacts.ArtifactPayload(
                kind,
                body=body,
                files=tuple(
                    {k: v for k, v in item.items() if k != "content"}
                    for item in context.get("files", [])
                ),
                omissions=tuple(context.get("omissions", [])),
                redaction=("credentials",)
                if any(item.get("redacted") for item in context.get("files", []))
                else (),
            ),
            base_head_sha=context.get("base_head_sha"),
            current_head_sha=context.get("current_head_sha"),
            step_execution_id=visit.execution_id,
            step_attempt_id=attempt_id,
            cycle_id=visit.cycle_id,
            source_kind="simulated" if self.simulated else "engine",
        )
        self._event(
            session,
            "artifact.recorded",
            {
                "artifact_id": manifest.id,
                "manifest_id": manifest.id,
                "schema_type": kind,
                "byte_length": manifest.byte_length,
                "content_hash": manifest.content_hash,
            },
            visit,
            attempt_id,
        )
        return manifest

    def _save_attempt(
        self,
        visit: visits.VisitState,
        attempt_id: str,
        result: AgentResult | LLMResult,
        validation_error: str | None,
    ) -> None:
        with self._write() as (session, run):
            unconfirmed_stop = bool(result.error and result.error.code == "process_not_responding")
            if not unconfirmed_stop:
                self.runtime.pop("active_call_owner", None)
            attempt = session.get(StepAttempt, attempt_id)
            assert attempt is not None
            can_handoff = (
                isinstance(result, AgentResult)
                and result.outcome == ExternalOutcome.UNAVAILABLE
                and result.can_handoff
            )
            can_fallback = (
                isinstance(result, LLMResult)
                and result.can_fallback
                and result.outcome == ExternalOutcome.UNAVAILABLE
                and bool(json.loads(attempt.selection_json).get("group_id"))
            )
            unknown = result.outcome in {
                ExternalOutcome.UNKNOWN,
                ExternalOutcome.TRANSPORT_DROPPED,
                ExternalOutcome.PROCESS_DIED,
            } or (
                result.outcome != ExternalOutcome.SUCCEEDED
                and not result.no_effect
                and not can_handoff
                and not can_fallback
                and result.outcome
                not in {ExternalOutcome.PERMISSION_DENIED, ExternalOutcome.INVALID_FORMAT}
            )
            attempt.status = (
                "unknown"
                if unknown
                else "succeeded"
                if result.outcome == ExternalOutcome.SUCCEEDED and validation_error is None
                else "failed"
            )
            confirmed_interrupt = bool(
                result.error
                and result.error.code == "interrupted"
                and (
                    result.no_effect
                    or (
                        run.state in {"pause_requested", "stop_requested"}
                        and result.error.details.get("interruption_confirmed")
                    )
                )
            )
            if confirmed_interrupt:
                attempt.status = "interrupted"
                if isinstance(result, AgentResult):
                    # The interrupted agent may have edited files. Compare the next
                    # dispatch against its stopped workspace, not its original input.
                    self.runtime["logical_evidence_hash"] = artifacts.compute_hash(
                        artifacts.encode(self._evidence_package(session))
                    )
                    self.runtime["interrupted_evidence_attempt_id"] = attempt_id
                current = self.runtime.get("current_agent_session", {})
                native = self.runtime.get("native_sessions", {}).get(current.get("session_key"), {})
                if (
                    run.state == "pause_requested"
                    and current.get("execution_id") == visit.execution_id
                    and native.get("session_id")
                    and result.error is not None
                    and result.error.details.get("interruption_confirmed")
                ):
                    self.runtime["agent_continuation"] = {
                        **current,
                        "session_id": native["session_id"],
                        "server_version": native.get("server_version"),
                    }
            selection = json.loads(attempt.selection_json)
            if can_fallback:
                self.runtime["next_candidate_index"] = selection["member_index"] + 1
                self.runtime["candidate_history"].append(
                    {
                        **selection,
                        "reason": result.error.code if result.error else "provider_unavailable",
                    }
                )
            if can_handoff:
                assert isinstance(result, AgentResult)
                prior_handoff = self.runtime.get("agent_handoff") or self.runtime.get(
                    "agent_continuation", {}
                ).get("handoff_context", {})
                if prior_handoff.get("execution_id") != visit.execution_id:
                    prior_handoff = {}
                self.runtime.pop("agent_continuation", None)
                self.runtime["next_candidate_index"] = selection["member_index"] + 1
                self.runtime["agent_handoff"] = {
                    "execution_id": visit.execution_id,
                    "attempt_id": attempt_id,
                    "model_id": selection.get("model_id"),
                    "reason": result.error.code if result.error else "provider_unavailable",
                    "last_output": result.raw_text[-8000:] or prior_handoff.get("last_output", ""),
                    "tool_calls": tool_summaries(
                        prior_handoff.get("tool_calls", []) + list(result.tool_calls[-20:])
                    ),
                    "workspace_changes_preserved": True,
                }
                if prior_handoff.get("original_prompt"):
                    self.runtime["agent_handoff"]["original_prompt"] = prior_handoff[
                        "original_prompt"
                    ]
                current = self.runtime.get("current_agent_session", {})
                native = self.runtime.get("native_sessions", {}).get(current.get("session_key"), {})
                agent_session = session.scalar(
                    select(AgentSession).where(
                        AgentSession.attempt_id == attempt_id,
                    )
                )
                if (
                    agent_session is not None
                    and agent_session.harness_kind in {"opencode", "antigravity"}
                    and native.get("session_id")
                    and agent_session.external_session_id == native["session_id"]
                ):
                    self.runtime["agent_handoff"]["native_session"] = {
                        **current,
                        **native,
                        "harness_profile_id": selection.get("harness_profile_id"),
                    }
                self.runtime["candidate_history"].append(
                    {
                        **selection,
                        "reason": self.runtime["agent_handoff"]["reason"],
                    }
                )
                handoff_evidence = self._evidence_package(session)
                if self.simulated or handoff_evidence["workspace_hash"] is not None:
                    self.runtime["logical_evidence_hash"] = artifacts.compute_hash(
                        artifacts.encode(handoff_evidence)
                    )
                # An unavailable Git proof must not replace the last valid one.
                # After recovery, unchanged files can continue; changes still
                # require reconciliation against the retained evidence.
            if (
                result.no_effect
                and result.error
                and result.error.retry_safety == "safe"
                and result.error.code != "interrupted"
            ):
                index = selection.get("member_index")
                if result.outcome == ExternalOutcome.UNAVAILABLE and index is not None:
                    self.runtime["next_candidate_index"] = index + 1
                elif result.outcome == ExternalOutcome.RETRYABLE_FAILURE:
                    retries = selection.get("retry_index", 0) + 1
                    if retries > self.nodes[visit.node_id].get("max_retries", 2):
                        if index is not None:
                            self.runtime["next_candidate_index"] = index + 1
                    else:
                        self.runtime[
                            "candidate_retries" if index is not None else "server_retries"
                        ] = retries
                        delay = min(0.25 * 2 ** (retries - 1), 5)
                        retry_after = result.error.details.get("retry_after_seconds")
                        if isinstance(retry_after, (int, float)) and retry_after >= 0:
                            delay = max(delay, float(retry_after))
                        self.runtime["retry_at"] = (
                            utc_now() + delay + random.uniform(0, min(delay * 0.1, 1))
                        )
            attempt.finished_at = None if unconfirmed_stop else utc_now()
            attempt.external_outcome = result.outcome.value
            attempt.retry_safety = result.error.retry_safety if result.error else "unsafe"
            attempt.error_code = validation_error or (result.error.code if result.error else None)
            attempt.error_details_json = (
                to_json(
                    artifacts.sanitize(
                        {
                            "message": result.error.message,
                            "details": result.error.details,
                            "no_effect": result.no_effect,
                            "can_handoff": can_handoff,
                            "can_fallback": can_fallback,
                            **(
                                {"tool_summary": tool_summaries(result.tool_calls)}
                                if isinstance(result, AgentResult)
                                else {}
                            ),
                        }
                    )
                )
                if result.error
                else None
            )
            if isinstance(result, (AgentResult, LLMResult)):
                attempt.tokens_used, attempt.cost_estimated, attempt.budget_quality = (
                    result.tokens_used,
                    result.cost_estimated,
                    result.budget_quality or "unknown",
                )
                if self.nodes[visit.node_id]["type"] in {"LLMRequest", "AgentTask"} or (
                    self.nodes[visit.node_id]["type"] == "GitCommit"
                    and self.snapshot["dependencies"]["nodes"][visit.node_id].get(
                        "generate_message"
                    )
                ):
                    self.runtime["tokens_used"] += result.tokens_used or 0
                    self.runtime["cost_estimated"] += result.cost_estimated or 0
                    self.runtime["budget_quality"] = (
                        "unknown"
                        if result.tokens_used is None or result.budget_quality in {None, "unknown"}
                        else result.budget_quality
                        if self.runtime["external_calls"] == 1
                        else "unknown"
                        if self.runtime["budget_quality"] == "unknown"
                        else "estimated"
                        if "estimated" in {self.runtime["budget_quality"], result.budget_quality}
                        else "observed"
                    )
                if result.error and isinstance(
                    result.error.details.get("retry_after_seconds"), (int, float)
                ):
                    self.runtime["retry_after_seconds"] = float(
                        result.error.details["retry_after_seconds"]
                    )
            result_schema = getattr(result, "result_schema", None) or (
                "agent_response" if isinstance(result, AgentResult) else "llm_response"
            )
            artifact = self._artifact(
                session,
                visit,
                result_schema,
                {
                    "raw_text": result.raw_text,
                    "validated": result.validated_result if validation_error is None else None,
                    "decision": result.decision if validation_error is None else None,
                    "error_code": attempt.error_code,
                },
                attempt_id,
            )
            attempt.result_artifact_id = artifact.id
            for agent_session in session.scalars(
                select(AgentSession).where(AgentSession.attempt_id == attempt_id)
            ):
                agent_session.finished_at = attempt.finished_at
                agent_session.last_message_preview = artifacts.sanitize(result.raw_text[:1000])
            self._event(
                session,
                "attempt.finished",
                {
                    "attempt_index": attempt.attempt_index,
                    "operation_id": attempt.operation_id,
                    "outcome": result.outcome.value,
                    "status": attempt.status,
                    "error_code": attempt.error_code,
                    "result_ref": artifact.id,
                    "elapsed_seconds": result.elapsed_seconds,
                },
                visit,
                attempt_id,
            )
            self._event(
                session,
                "budget.updated",
                {
                    "external_calls": self.runtime["external_calls"],
                    "tokens_used": self.runtime["tokens_used"],
                    "cost_estimated": self.runtime["cost_estimated"],
                    "quality": self.runtime["budget_quality"],
                },
                visit,
                attempt_id,
            )
            self._persist(run)

    def _finish_visit(
        self, node: dict[str, Any], visit: visits.VisitState, result: AgentResult | LLMResult | None
    ) -> RunnerResult | None:
        if node["type"] == "End":
            self._close_harness_live()
        if not self._stop_processes_if_requested(terminal=node["type"] == "End"):
            return self._waiting("process_not_responding", {"reason": "local_tree_alive"}, visit)
        checkpoint_hash = self._control_checkpoint()
        if node["type"] == "End" and self.snapshot.get("plan"):
            from agents_ide.engine.plan_control import plan_summary

            with self.session_factory() as plan_session:
                remaining = plan_summary(plan_session, self.run_id).remaining
            final = self.runtime.get("plan_final_check", {})
            needs_final = any(
                n.get("config", {}).get("operation") == "record_final_check"
                for n in self.nodes.values()
            )
            if remaining or (
                needs_final
                and (
                    not final.get("complete")
                    or final.get("workspace_hash")
                    != context_sources.workspace_hash(
                        Path(self.snapshot["workspace"]["workspace_path"]),
                        max_bytes=self.workspace_fingerprint_limit_bytes,
                    )
                )
            ):
                return self._waiting(
                    "missing_data",
                    {"reason": "plan_not_fully_verified", "remaining": list(remaining)},
                    visit,
                )
        with self._write() as (session, run):
            execution = session.get(StepExecution, visit.execution_id)
            assert execution is not None
            execution.status, execution.finished_at = "succeeded", utc_now()
            for key in ("agent_continuation", "current_agent_session"):
                if self.runtime.get(key, {}).get("execution_id") == visit.execution_id:
                    self.runtime.pop(key, None)
            from agents_ide.services.run_messages import close_messages

            close_messages(session, run)
            if result:
                execution.decision = {"passed": "true", "failed": "false"}.get(
                    result.decision or ""
                )
                execution.validated_result_json = to_json(
                    result.validated_result if result.validated_result is not None else {}
                )
                attempt = session.get(StepAttempt, run.current_attempt_id)
                assert attempt is not None
                execution.raw_result_ref = attempt.result_artifact_id
                execution.evidence_manifest_id = (
                    attempt.result_artifact_id
                    if node["type"] == "CollectContext"
                    else attempt.request_artifact_id
                )
            session.flush()
            context = self._context(session)
            edges = [
                e
                for e in self.snapshot["graph"]["edges"]
                if (e.get("from") or e.get("source") or e.get("from_node")) == node["id"]
            ]
            truth: str | None = None
            if node["type"] == "Condition":
                truth = evaluate_truth(ASTNode.from_json(node["expression"]), context).value
                execution.decision = truth
                edges = [e for e in edges if e.get("when") == truth]
                self._event(
                    session,
                    "condition.evaluated",
                    {
                        "result": {"true": True, "false": False}.get(truth),
                        "expression_ref": node["id"],
                    },
                    visit,
                )
            self._event(
                session,
                "node.left",
                {
                    "visit_index": visit.visit_index,
                    "cycle_id": visit.cycle_id,
                    "decision": {"true": True, "false": False}.get(execution.decision or ""),
                    "result_ref": execution.raw_result_ref,
                },
                visit,
            )
            if node["type"] == "End":
                self.runtime["next_node_id"] = None
                if control := self._apply_controls(
                    session, run, allow_pause=False, checkpoint_hash=checkpoint_hash
                ):
                    return control
                # Pause at End is satisfied by completion, with an audited command.
                for command in session.scalars(
                    select(CommandJournal).where(
                        CommandJournal.run_id == run.id, CommandJournal.status == "accepted"
                    )
                ):
                    command.status, command.applied_at = "applied", utc_now()
                    command.response_json = to_json({"state": "completed"})
                    self._event(
                        session,
                        "control.applied",
                        {"status": "applied", "command_type": command.command_type},
                        command_id=command.command_id,
                    )
                return self._state(session, run, "completed")
            if len(edges) != 1:
                raise ASTError("Ambiguous runtime transition")
            edge = edges[0]
            target = edge.get("to") or edge.get("target") or edge.get("to_node")
            loop = edge.get("loop")
            from agents_ide.engine.loops import loop_key as get_loop_key
            from agents_ide.engine.loops import loop_limit

            loop_key = get_loop_key(loop, self.runtime) if loop else ""
            if loop:
                count = self.runtime["loop_counts"].get(loop_key, 0)
                limit = (
                    "max_backward_transitions"
                    if self.enforce_limits
                    and self.runtime["backward_transitions"]
                    >= self._limits()["max_backward_transitions"]
                    else f"loop:{loop['id']}"
                    if count >= loop_limit(loop, self.runtime)
                    else None
                )
                if limit:
                    reason = WaitingReason(
                        code="limit_exceeded",
                        details={"limit": limit, "node_id": node["id"]},
                        allowed_actions=["resolve", "resume", "pause", "stop", "cancel"],
                    )
                    run.resume_target_json = to_json(
                        {
                            "action": "dispatch_next",
                            "blocked_edge": edge,
                            "node_id": node["id"],
                            "execution_id": visit.execution_id,
                            "blockers": ["limit_exceeded"],
                        }
                    )
                    return self._state(session, run, "waiting_input", reason)
            updates = apply_assignments(edge.get("assignments", {}), context)
            self.runtime["work"].update({key: value.raw for key, value in updates.items()})
            if (
                loop
                and self.snapshot.get("plan")
                and self.nodes[target]["type"] == "AgentTask"
                and self.runtime["work"]["mode"] == "repair"
            ):
                from agents_ide.domain.common import content_hash
                from agents_ide.engine.plan_control import load_plan_items

                feedback = self.runtime["work"].get("plan_feedback", {})
                findings = feedback.get("item_results", []) if isinstance(feedback, dict) else []
                signature = content_hash(
                    {
                        "code": context_sources.workspace_hash(
                            Path(self.snapshot["workspace"]["workspace_path"]),
                            max_bytes=self.workspace_fingerprint_limit_bytes,
                        ),
                        "items": [
                            (i.item_id, i.status) for i in load_plan_items(session, self.run_id)
                        ],
                        "findings": sorted(
                            (
                                str(i.get("plan_item_id")),
                                sorted(str(f).strip().lower() for f in i.get("findings", [])),
                            )
                            for i in findings
                        ),
                    }
                )
                key = self.runtime["work"]["scope"]
                previous = self.runtime.setdefault("plan_progress", {}).get(key, {})
                stalls = (
                    previous.get("stalls", 0) + 1 if previous.get("signature") == signature else 0
                )
                self.runtime["plan_progress"][key] = {"signature": signature, "stalls": stalls}
                if stalls >= 2 and self.enforce_limits:
                    reason = WaitingReason(
                        code="no_progress",
                        details={"node_id": node["id"], "scope": key},
                        allowed_actions=["resolve", "stop", "cancel"],
                    )
                    run.resume_target_json = to_json(
                        {
                            "action": "dispatch_next",
                            "blocked_edge": edge,
                            "node_id": node["id"],
                            "execution_id": visit.execution_id,
                            "blockers": ["no_progress"],
                        }
                    )
                    return self._state(session, run, "waiting_input", reason)
            if loop:
                self.runtime["loop_counts"][loop_key] = (
                    self.runtime["loop_counts"].get(loop_key, 0) + 1
                )
                self.runtime["backward_transitions"] += 1
                self.runtime["cycle_id"] += 1
                self.runtime["work"]["cycle_id"] = self.runtime["cycle_id"]
                from agents_ide.engine.loops import loop_body_nodes

                # Reset the visible iteration without invalidating results used
                # by expressions or removing earlier attempts from history.
                self.runtime.setdefault("loop_observation_cycles", {}).update(
                    dict.fromkeys(
                        loop_body_nodes(self.snapshot["graph"], edge), self.runtime["cycle_id"]
                    )
                )
            self.runtime["next_node_id"] = target
            self.runtime["last_transition"] = {
                "edge_id": edge.get("id") or edge.get("edge_id"),
                "source_node_id": node["id"],
                "target": target,
                "backward": bool(loop),
                "reason": truth or "single_edge",
                "cycle_id": self.runtime["cycle_id"],
            }
            run.resume_target_json = to_json(
                {"action": "dispatch_next", "node_id": target, "blockers": []}
            )
            run.state_version += 1
            self._persist(run)
            assignments_ref = None
            if edge.get("assignments"):
                assignments_ref = self._artifact(
                    session,
                    visit,
                    "transition_assignments",
                    {
                        "assignments": edge["assignments"],
                        "values": {key: value.raw for key, value in updates.items()},
                    },
                ).id
            self._event(
                session,
                "transition.selected",
                {
                    "edge_id": edge.get("id") or edge.get("edge_id"),
                    "source_node_id": node["id"],
                    "target": target,
                    "backward": bool(loop),
                    "reason": truth or "single_edge",
                    "assignments_ref": assignments_ref,
                    "cycle_id": self.runtime["cycle_id"],
                },
                visit,
            )
            if control := self._apply_controls(session, run, checkpoint_hash=checkpoint_hash):
                return control
        return None


def call_adapter(
    adapter: AgentAdapter | LLMAdapter, request: AgentAdapterRequest | LLMAdapterRequest
) -> AgentResult | LLMResult:
    return adapter.run(request)  # type: ignore[arg-type]


async def run_async(runner: Runner, run_id: str) -> RunnerResult:
    return await asyncio.to_thread(runner.execute, run_id)
