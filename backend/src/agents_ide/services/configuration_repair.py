"""Review and apply a run-local model-stage repair at a stopped boundary."""

import json
from copy import deepcopy
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from agents_ide.domain.common import content_hash
from agents_ide.domain.graph_preflight import _candidates
from agents_ide.domain.graph_validation import validate_graph
from agents_ide.domain.schemas import ApiModel, ApiOutput, _reject_credentials
from agents_ide.engine.run_configuration import effective_snapshot
from agents_ide.errors import AppError
from agents_ide.persistence.models import HarnessProfile, QueueJob, Run, StepExecution
from agents_ide.services.harness_discovery import executable_problem
from agents_ide.services.mapping import get_or_404
from agents_ide.services.settings import capture_dependencies, policy_hash

EFFECT = (
    "Настройки сохранятся только для этого этапа в текущем запуске. Этап повторится "
    "с начала в новой сессии; завершённые этапы и история сохранятся, файлы не откатываются. "
    "Шаблон и общие настройки не изменятся. Агент сможет выполнять действия согласно "
    "выбранному профилю. Доступность модели и рабочая область проверяются снова при запуске."
)


class ConfigurationRepairDraft(ApiModel):
    config: dict[str, Any] | None = None


class ConfigurationRepairSelection(ApiModel):
    node_id: str = Field(min_length=1, max_length=128)
    execution_id: str = Field(min_length=1, max_length=32)
    config: dict[str, Any]


class HarnessExecutableReview(ApiOutput):
    profile_id: str
    name: str
    harness_kind: str
    pinned_path: str | None
    current_path: str | None
    pinned_problem: str | None
    current_problem: str | None
    changed: bool
    can_refresh: bool


def harness_executables(
    session: Session, run: Run, dependencies: dict[str, Any] | None = None
) -> list[HarnessExecutableReview]:
    snapshot = effective_snapshot(run)
    pinned = snapshot["dependencies"].get("harness_profiles", {})
    config = (dependencies or snapshot["dependencies"])["nodes"].get(run.current_node_id, {})
    refs = list(
        dict.fromkeys(
            candidate["harness_profile_id"]
            for candidate in config.get("candidates", [])
            if candidate.get("harness_profile_id") and candidate.get("enabled", True)
        )
    )
    if not refs and config.get("harness_profile_id"):
        refs = [config["harness_profile_id"]]
    result = []
    for ref in refs:
        profile = session.get(HarnessProfile, ref)
        previous = pinned.get(ref, {}).get("executable_path")
        current = profile.executable_path if profile else None
        result.append(
            HarnessExecutableReview(
                profile_id=ref,
                name=profile.name if profile else ref,
                harness_kind=profile.harness_kind
                if profile
                else pinned.get(ref, {}).get("harness_kind", "unknown"),
                pinned_path=previous,
                current_path=current,
                pinned_problem=executable_problem(previous),
                current_problem=executable_problem(current),
                changed=previous != current,
                can_refresh=bool(profile and profile.archived_at is None),
            )
        )
    return result


class ConfigurationRepairReview(ApiOutput):
    run_id: str
    node_id: str
    execution_id: str | None
    node_type: Literal["AgentTask", "LLMRequest"]
    state_version: int
    comparison_id: str
    current_config: dict[str, Any]
    config: dict[str, Any]
    candidates: list[dict[str, Any]]
    harnesses: list[HarnessExecutableReview]
    can_apply: bool
    blockers: list[str]
    errors: list[dict[str, Any]]
    effect: str = EFFECT


def can_review(run: Run) -> bool:
    waiting = json.loads(run.waiting_reason_json or "{}")
    return (
        run.state == "waiting_input"
        and waiting.get("code") == "configuration_invalid"
        and any(
            node["id"] == run.current_node_id and node["type"] in {"AgentTask", "LLMRequest"}
            for node in effective_snapshot(run)["graph"]["nodes"]
        )
    )


def _review(
    session: Session, run: Run, config: dict[str, Any] | None
) -> tuple[ConfigurationRepairReview, dict[str, Any]]:
    from agents_ide.services.run_controls import unsettled_attempts
    from agents_ide.services.stage_restart import restart_blocked_reason
    from agents_ide.worker.processes import stored_processes_stopped

    if not can_review(run):
        raise AppError(
            "configuration_repair_unavailable", "Этап больше не ожидает исправления настроек.", 409
        )
    snapshot = effective_snapshot(run)
    runtime = json.loads(run.runtime_json)
    node = next(n for n in snapshot["graph"]["nodes"] if n["id"] == run.current_node_id)
    current = deepcopy(node.get("config", {}))
    proposed = deepcopy(config if config is not None else current)
    blockers: list[str] = []
    execution = (
        session.get(StepExecution, run.current_execution_id) if run.current_execution_id else None
    )
    reason = restart_blocked_reason(session, run, runtime, node["type"], execution)
    if reason:
        blockers.append(reason)
    if snapshot.get("origin") == "imported":
        blockers.append("Изменённый импорт требует проверки и подтверждения при новом запуске.")
    if proposed.get("plan_check") != current.get("plan_check"):
        blockers.append("Проверку плана нельзя менять при исправлении конфигурации этапа.")
    job = session.scalar(select(QueueJob).where(QueueJob.run_id == run.id))
    if (job and job.claimed_by is not None) or unsettled_attempts(session, run):
        blockers.append("Дождитесь завершения прежних операций запуска.")
    if not stored_processes_stopped(session, run):
        blockers.append("Остановка прежнего исполнителя не подтверждена.")
    try:
        _reject_credentials(proposed)
    except ValueError as exc:
        raise AppError(
            "configuration_repair_invalid", "Секреты храните в настройках подключения.", 422
        ) from exc

    graph = deepcopy(snapshot["graph"])
    edited = next(n for n in graph["nodes"] if n["id"] == node["id"])
    edited["config"] = proposed
    report = validate_graph(graph, inputs=snapshot["input"]["values"])
    report.preview = {
        "setting_sources": snapshot.get("setting_sources", {}),
        "execution_mode": snapshot.get("execution_mode", "real"),
        "candidates": {},
        "data_destinations": [],
    }
    dependencies = deepcopy(snapshot["dependencies"])
    errors: list[dict[str, Any]] = []
    # Capture just this node; unrelated stages retain their pinned configuration.
    settings = deepcopy(snapshot["resolved_settings"])
    role = proposed.get("role")
    settings["model_selections"] = {
        key: value
        for key, value in settings.get("model_selections", {}).items()
        if key == role and "model_selection" not in proposed
    }
    if report.ok:
        try:
            captured = capture_dependencies(session, {"nodes": [edited]}, settings)
            _candidates(session, edited, captured["nodes"][node["id"]], captured, settings, report)
            for key in ("nodes", "harness_profiles", "provider_connections", "model_groups"):
                dependencies.setdefault(key, {}).update(captured[key])
        except AppError as exc:
            errors.append({"code": exc.code, "message": exc.message})
    errors.extend(issue.to_dict() for issue in report.errors)
    harnesses = harness_executables(session, run, dependencies)
    if snapshot.get("execution_mode", "real") == "real":
        errors.extend(
            {
                "code": "harness_executable_invalid",
                "message": f"{item.name}: {item.current_problem} "
                "Нажмите «Найти агент и обновить модели».",
                "profile_id": item.profile_id,
            }
            for item in harnesses
            if item.current_problem
        )
    configuration = {
        **runtime.get("template_configuration", {}),
        "graph": graph,
        "dependencies": dependencies,
        "execution_hash": content_hash(
            {
                "previous": snapshot["execution_hash"],
                "graph": graph,
                "dependencies": dependencies,
            }
        ),
        "policy_hash": policy_hash({**snapshot["resolved_settings"], **dependencies}),
    }
    comparison = content_hash(
        {
            "run_id": run.id,
            "state_version": run.state_version,
            "execution_id": run.current_execution_id,
            "attempt_id": run.current_attempt_id,
            "waiting": run.waiting_reason_json,
            "snapshot": snapshot,
            "config": proposed,
            "configuration": configuration,
        }
    )
    return ConfigurationRepairReview(
        run_id=run.id,
        node_id=node["id"],
        execution_id=run.current_execution_id,
        node_type=node["type"],
        state_version=run.state_version,
        comparison_id=comparison,
        current_config=current,
        config=proposed,
        candidates=report.preview["candidates"].get(node["id"], []),
        harnesses=harnesses,
        can_apply=not blockers and not errors,
        blockers=blockers,
        errors=errors,
    ), configuration


def review_configuration(
    session: Session, run_id: str, draft: ConfigurationRepairDraft
) -> ConfigurationRepairReview:
    review, _ = _review(session, get_or_404(session, Run, run_id), draft.config)
    return review


def prepare_configuration(
    session: Session, run: Run, selection: ConfigurationRepairSelection, comparison_id: str
) -> dict[str, Any]:
    review, configuration = _review(session, run, selection.config)
    if (
        selection.node_id != review.node_id
        or selection.execution_id != review.execution_id
        or comparison_id != review.comparison_id
    ):
        raise AppError(
            "configuration_repair_stale",
            "Настройки или запуск изменились. Повторите проверку.",
            409,
        )
    if not review.can_apply:
        raise AppError(
            "configuration_repair_blocked",
            "Исправьте ошибки перед повтором этапа.",
            409,
            {"blockers": review.blockers, "errors": review.errors},
        )
    return configuration
