"""Read-only preflight; network calls and repository mutations are never probes."""

from __future__ import annotations

import json
import shutil
from copy import deepcopy
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator
from sqlalchemy.orm import Session

from agents_ide.domain.graph_ast import ASTError, ASTNode, EvaluationContext, Value, evaluate
from agents_ide.domain.graph_validation import (
    ValidationIssue,
    ValidationReport,
    check_relative_path,
    check_version_features,
    validate_graph,
    validate_parameters,
)
from agents_ide.domain.schemas import (
    PlanningSource,
    SettingsOverrides,
    SingleAgentSpec,
    _reject_credentials,
)
from agents_ide.domain.single_agent import (
    build_single_agent_graph,
    filter_single_agent_configuration,
)
from agents_ide.domain.workspace import GitMetadata, collect_workspace
from agents_ide.errors import AppError
from agents_ide.persistence.models import (
    HarnessProfile,
    PipelineBinding,
    PipelineVersion,
    Project,
    ProviderConnection,
)
from agents_ide.services.settings import capture_dependencies, execution_hash, resolve_configuration


def preflight(
    session: Session,
    binding: PipelineBinding,
    *,
    inputs: dict[str, Any] | None = None,
    overrides: SettingsOverrides | None = None,
    execution_mode: str = "real",
    fake_scenario: dict[str, Any] | None = None,
    workspace_state: tuple[str, str, int, int, GitMetadata | None] | None = None,
    single_agent: SingleAgentSpec | None = None,
    planning_source: PlanningSource | None = None,
) -> ValidationReport:
    version = session.get(PipelineVersion, binding.version_id)
    project = session.get(Project, binding.project_id)
    if version is None or project is None:
        raise AppError("not_found", "Версия или проект не найдены", 404)
    if single_agent is not None:
        graph = build_single_agent_graph(version, single_agent)
    else:
        graph = json.loads(version.graph_json)
    if planning_source is not None:
        from agents_ide.services.planning import planning_inputs

        inputs = planning_inputs(session, planning_source, binding.project_id, inputs or {})
    values = {**json.loads(version.inputs_json), **(inputs or {})}
    report = validate_graph(graph, inputs=values)
    check_version_features(
        version.schema_version, json.loads(version.required_features_json), report
    )
    if not report.ok:
        return report
    try:
        _reject_credentials(values)
    except ValueError:
        report.add_error(
            ValidationIssue(
                "inputs_credentials_forbidden", "Секреты должны храниться в SecretStore"
            )
        )
        return report
    if binding.archived_at is not None or project.archived_at is not None:
        report.add_error(
            ValidationIssue("configuration_archived", "Привязка или проект архивированы")
        )
    for error in Draft202012Validator(graph.get("input_schema", {})).iter_errors(values):
        report.add_error(
            ValidationIssue(
                "input_invalid",
                "Обязательные входы отсутствуют или имеют неверный тип",
                details={
                    "path": list(error.path),
                    "rule": error.validator,
                    **(
                        {
                            "missing": [
                                key for key in error.validator_value if key not in error.instance
                            ]
                        }
                        if error.validator == "required" and isinstance(error.instance, dict)
                        else {}
                    ),
                },
            )
        )
    configuration, sources = resolve_configuration(binding, version, overrides)
    from agents_ide.operations.storage import settings_for

    if not settings_for(session).enforce_execution_limits:
        configuration["limit_overrides"] = {}
    if single_agent is not None:
        filter_single_agent_configuration(configuration, sources, single_agent, graph)
    limit_caps = {
        "max_calls": 10000,
        "max_node_visits": 1000,
        "max_backward_transitions": 200,
        "max_duration_seconds": 86400,
    }
    for key, limit in configuration["limit_overrides"].items():
        if (
            key not in limit_caps
            or not float(limit).is_integer()
            or not 0 < limit <= limit_caps[key]
        ):
            report.add_error(
                ValidationIssue(
                    "budget_unsupported",
                    "Неизвестный или неподдержанный строгий лимит",
                    details={"limit": key},
                )
            )
    report.preview = {
        "resolved_settings": configuration,
        "setting_sources": sources,
        "inputs": values,
        "candidates": {},
        "commands": [],
        "data_destinations": [],
        "permissions": {
            "status": "declared",
            "autonomous_write": "per_harness_settings",
            "commands": "pinned_argv",
        },
        "dispatch_ready": False,
        "mutable_checks_required_before_dispatch": True,
        "requires_trust": getattr(version, "origin", "local") == "imported",
    }
    if single_agent is not None:
        report.preview["single_agent"] = {
            **single_agent.model_dump(mode="json"),
            "node_id": graph["nodes"][1]["id"],
            "selection": configuration["model_selections"].get(single_agent.role),
        }
        report.preview["graph"] = graph
    report.preview["dispatch_checks"] = [
        "workspace_reservation",
        "directory_identity",
        "resource_version",
        "native_credentials",
        "model_parameters",
        "process_ownership",
        "command_fingerprint",
        "git_baseline_and_hooks",
    ]
    if configuration["dirty_policy"] == "allow_nonoverlap" and any(
        n["type"] in {"AgentTask", "Command"} for n in graph["nodes"]
    ):
        report.add_error(
            ValidationIssue(
                "policy_unsupported",
                "allow_nonoverlap requires an adapter with enforced write isolation; use strict",
            )
        )
    try:
        dependencies = capture_dependencies(session, graph, configuration)
    except AppError as exc:
        report.add_error(ValidationIssue(exc.code, exc.message, details=exc.details or {}))
        return report
    report.execution_hash = execution_hash(
        version,
        configuration,
        dependencies,
        values,
        execution_mode=execution_mode,
        fake_scenario=fake_scenario,
        graph=graph if single_agent is not None else None,
        single_agent_role=single_agent.role if single_agent is not None else None,
    )
    report.preview["execution_mode"] = execution_mode
    report.preview["simulated"] = execution_mode == "simulated"
    if single_agent is not None:
        report.features = sorted({*report.features, "single_agent"})
    report.features = sorted(set(report.features) | set(json.loads(version.required_features_json)))
    if dependencies["model_groups"]:
        report.features = sorted({*report.features, "model_groups"})
    if getattr(version, "origin", "local") == "imported":
        report.add_warning(
            ValidationIssue(
                "import_trust_required", "Run требует trusted_execution_hash из этого preflight"
            )
        )
    workspace = Path(project.workspace_normalized_path)
    try:
        _, normalized, dev, ino, git = workspace_state or collect_workspace(
            project.workspace_entered_path
        )
        workspace = Path(normalized)
        isolated = configuration.get("workspace_mode") == "worktree"
        if (dev, ino) != (project.workspace_identity_dev, project.workspace_identity_ino):
            report.add_error(
                ValidationIssue("workspace_conflict", "Идентичность рабочего каталога изменилась")
            )
        report.preview["git_plan"] = {
            "branch_policy": configuration["branch_policy"],
            "dirty_policy": configuration["dirty_policy"],
            "repository": git.root_path if git else None,
            "head": git.head_sha if git else None,
            "branch": git.default_branch if git else None,
            "dirty": git.dirty if git else False,
            "will_switch_branch": bool(git and configuration["branch_policy"] == "run_branch"),
            "workspace_mode": configuration.get("workspace_mode", "project"),
            "will_create_worktree": isolated,
            "hooks_and_baseline": "unverified",
            "mutations_performed": False,
        }
        if isolated:
            report.preview["git_plan"]["will_switch_branch"] = False
            if configuration["branch_policy"] != "run_branch":
                report.add_error(
                    ValidationIssue("configuration_invalid", "Worktree требует отдельную ветку")
                )
            if git is None or not git.head_sha:
                report.add_error(
                    ValidationIssue(
                        "git_repository_required", "Worktree требует Git-репозиторий с коммитом"
                    )
                )
            elif Path(git.root_path) != workspace:
                report.add_error(
                    ValidationIssue("workspace_conflict", "Worktree требует корень репозитория")
                )
            else:
                from agents_ide.engine.git_commit import git_fingerprint
                from agents_ide.engine.worktrees import worktree_path

                target = worktree_path(workspace, "<run_id>")
                fingerprint = git_fingerprint(workspace)
                git_dependencies = {"fingerprint": fingerprint, "executable": shutil.which("git")}
                dependencies["git"] = git_dependencies
                report.preview["git_dependencies"] = git_dependencies
                report.preview["git_plan"].update(
                    worktree_path=str(target),
                    starts_from="committed_head",
                    hooks_and_baseline="checked_at_worktree_dispatch",
                    hooks=list(fingerprint["hooks"]),
                    signing_required=fingerprint["signing_required"],
                )
        if not isolated and any(n["type"] == "GitCommit" for n in graph["nodes"]):
            if git is None or not git.head_sha:
                report.add_error(
                    ValidationIssue(
                        "git_repository_required", "GitCommit требует репозиторий с HEAD"
                    )
                )
            else:
                from agents_ide.engine.git_commit import capture_baseline, normalize_allowlist
                from agents_ide.services.general_settings import workspace_fingerprint_limit_bytes

                allowed: set[str] = set()
                for node in graph["nodes"]:
                    if node["type"] != "GitCommit":
                        continue
                    raw = node.get("config", {}).get("allowlist", ["**"])
                    if isinstance(raw, dict):
                        raw = evaluate(
                            ASTNode.from_json(raw),
                            EvaluationContext(inputs={k: Value.of(v) for k, v in values.items()}),
                        ).raw
                    allowed.update(normalize_allowlist(raw))
                baseline = capture_baseline(
                    workspace,
                    "preflight",
                    tuple(allowed),
                    dirty_policy=configuration["dirty_policy"],
                    max_bytes=workspace_fingerprint_limit_bytes(session),
                )
                if configuration["branch_policy"] == "current" and baseline.branch is None:
                    report.add_error(
                        ValidationIssue("git_detached_head", "current requires a branch")
                    )
                git_dependencies = {
                    "fingerprint": baseline.fingerprint,
                    "executable": shutil.which("git"),
                }
                dependencies["git"] = git_dependencies
                report.preview["git_dependencies"] = git_dependencies
                report.preview["git_plan"].update(
                    hooks_and_baseline="checked_read_only",
                    hooks=list(baseline.hooks),
                    signing_required=baseline.signing_required,
                )
    except AppError as exc:
        report.add_error(ValidationIssue(exc.code, exc.message))
    except (OSError, ValueError, TypeError) as exc:
        report.add_error(ValidationIssue("git_preflight_failed", type(exc).__name__))
    if any(n["type"] == "PlanControl" for n in graph["nodes"]):
        from agents_ide.engine.plan_control import normalize_plan

        try:
            report.preview["plan"] = normalize_plan(values)
        except AppError as exc:
            report.add_error(ValidationIssue(exc.code, exc.message))
    all_command_ids: set[str] = set()
    pinned_programs: dict[str, dict[str, str]] = {}
    for node in graph["nodes"]:
        node_id = node["id"]
        config = dependencies["nodes"][node_id]
        if node["type"] == "GitCommit" and config.get("generate_message"):
            _candidates(
                session,
                {**node, "type": "LLMRequest"},
                config["message_generation"],
                dependencies,
                configuration,
                report,
            )
        if node["type"] in ("AgentTask", "LLMRequest"):
            _candidates(session, node, config, dependencies, configuration, report)
            if single_agent is not None:
                for candidate in report.preview["candidates"].get(node_id, []):
                    if single_agent.selection is not None:
                        candidate["selection_source"] = "run"
                    candidate["parameter_sources"].update(
                        dict.fromkeys(single_agent.parameters or {}, "run")
                    )
        if node["type"] == "Command":
            commands = config["commands"]
            if isinstance(commands, dict):
                try:
                    ctx = EvaluationContext(inputs={k: Value.of(v) for k, v in values.items()})
                    commands = evaluate(ASTNode.from_json(commands), ctx).raw
                    # Reuse the same command schema and semantic validation after resolving input.
                    resolved_graph = deepcopy(graph)
                    next(n for n in resolved_graph["nodes"] if n["id"] == node_id)["config"][
                        "commands"
                    ] = commands
                    resolved_report = validate_graph(resolved_graph, inputs=values)
                    if not resolved_report.ok:
                        raise ASTError("Invalid command input")
                except (ASTError, ValueError, TypeError):
                    report.add_error(
                        ValidationIssue(
                            "command_input_invalid",
                            "Вход не содержит допустимый список команд",
                            node_id,
                        )
                    )
                    continue
            all_command_ids.update(c["id"] for c in commands)
            for command in commands:
                program = command["program"]
                from agents_ide.engine.commands import (
                    command_environment,
                    parse_command_list,
                    resolve_program,
                )

                try:
                    parse_command_list([command])
                    environment = command_environment(command.get("env"))
                    resolved = resolve_program(program, workspace, environment.get("PATH"))
                except AppError:
                    resolved = None
                if resolved is not None:
                    pinned_programs.setdefault(node_id, {})[command["id"]] = resolved
                if resolved is None:
                    report.add_error(
                        ValidationIssue(
                            "command_unavailable",
                            "Программа команды не найдена",
                            node_id,
                            details={"command_id": command["id"]},
                        )
                    )
                try:
                    cwd = _local_path(workspace, command.get("cwd", "."))
                    if not cwd.is_dir():
                        raise ASTError("cwd not available")
                except (ASTError, OSError, RuntimeError):
                    report.add_error(
                        ValidationIssue(
                            "command_cwd_invalid",
                            "cwd команды недоступен или выходит за workspace",
                            node_id,
                        )
                    )
                report.preview["commands"].append(
                    {"node_id": node_id, **command, "resolved_program": resolved}
                )
        if node["type"] == "CollectContext":
            paths_value = config.get("context_paths", [])
            if isinstance(paths_value, dict):
                paths_value = evaluate(
                    ASTNode.from_json(paths_value),
                    EvaluationContext(inputs={k: Value.of(v) for k, v in values.items()}),
                ).raw
            if not isinstance(paths_value, list) or any(
                not isinstance(x, str) for x in paths_value
            ):
                report.add_error(
                    ValidationIssue("input_invalid", "Context paths require a list", node_id)
                )
                continue
            paths = paths_value + [s["path"] for s in config.get("sources", []) if "path" in s]
            for path_text in paths:
                try:
                    _local_path(workspace, path_text)
                except (ASTError, OSError, RuntimeError):
                    report.add_error(
                        ValidationIssue(
                            "context_path_invalid",
                            "Путь контекста выходит за разрешённую область",
                            node_id,
                        )
                    )
    if set(configuration["command_filter"]) - all_command_ids:
        report.add_error(
            ValidationIssue("command_filter_invalid", "Фильтр содержит неизвестный ID команды")
        )
    if execution_mode == "simulated":
        unsupported = [
            n["id"]
            for n in graph["nodes"]
            if n["type"] not in {"Start", "End", "Condition", "AgentTask", "LLMRequest"}
        ]
        if unsupported:
            report.add_error(
                ValidationIssue(
                    "node_executor_unimplemented",
                    "Исполнитель узла ожидает следующих этапов",
                    details={"node_ids": unsupported},
                )
            )
        for response in (fake_scenario or {}).get("responses", []):
            if response["node_id"] not in {
                n["id"] for n in graph["nodes"] if n["type"] in {"AgentTask", "LLMRequest"}
            }:
                report.add_error(
                    ValidationIssue(
                        "fake_node_unknown", "Сценарий ссылается на неизвестного исполнителя"
                    )
                )
        report.preview["dispatch_ready"] = report.ok
        report.preview["permissions"] = {
            "status": "simulated",
            "network": False,
            "writes": "private_test_workspace",
        }
        report.preview["data_destinations"] = [{"kind": "local_simulation", "network": False}]
        report.warnings = [
            w
            for w in report.warnings
            if w.code not in {"runtime_unimplemented", "capabilities_unverified"}
        ]
    elif fake_scenario is not None:
        report.add_error(
            ValidationIssue("simulation_mode_required", "Сценарий требует явного simulated-режима")
        )
    if pinned_programs:
        dependencies["command_programs"] = pinned_programs
        report.preview["command_programs"] = pinned_programs
        report.execution_hash = execution_hash(
            version,
            configuration,
            dependencies,
            values,
            execution_mode=execution_mode,
            fake_scenario=fake_scenario,
            graph=graph if single_agent is not None else None,
            single_agent_role=single_agent.role if single_agent is not None else None,
        )
    if execution_mode == "real" and all(
        n["type"]
        in {
            "Start",
            "End",
            "Condition",
            "Command",
            "CollectContext",
            "LLMRequest",
            "AgentTask",
            "GitCommit",
            "PlanControl",
        }
        for n in graph["nodes"]
    ):
        report.warnings = [w for w in report.warnings if w.code != "runtime_unimplemented"]
        report.preview["dispatch_ready"] = report.ok
    report.execution_hash = execution_hash(
        version,
        configuration,
        dependencies,
        values,
        execution_mode=execution_mode,
        fake_scenario=fake_scenario,
        graph=graph if single_agent is not None else None,
        single_agent_role=single_agent.role if single_agent is not None else None,
    )
    return report


def _local_path(workspace: Path, text: str) -> Path:
    check_relative_path(text)
    target = (workspace / text).resolve()
    if not target.is_relative_to(workspace.resolve()):
        raise ASTError("Path escaped workspace")
    return target


def _candidates(
    session: Session,
    node: dict[str, Any],
    config: dict[str, Any],
    dependencies: dict[str, Any],
    configuration: dict[str, Any],
    report: ValidationReport,
) -> None:
    node_id = node["id"]
    agent = node["type"] == "AgentTask"
    candidates = config.get("candidates")
    if candidates is None:
        ref = config.get("harness_profile_id" if agent else "connection_id")
        model = config.get("model")
        if not ref or not model:
            report.add_error(
                ValidationIssue(
                    "model_selection_missing",
                    "Роль или узел не выбирает исполнителя и модель",
                    node_id,
                )
            )
            return
        candidates = [
            {
                "id": None,
                "member_index": 0,
                "enabled": True,
                "model_id": model,
                "harness_profile_id": ref if agent else None,
                "provider_connection_id": None if agent else ref,
                "params": config.get("params", {}),
                "parameter_sources": {},
            }
        ]
    rows = []
    usable = 0
    role = node.get("config", {}).get("role")
    choice_source = (
        "node"
        if "model_selection" in node.get("config", {})
        else report.preview["setting_sources"].get(f"model_selections.{role}", "legacy_direct")
    )
    for candidate in candidates:
        row = deepcopy(candidate)
        row["selection_source"] = choice_source
        reason = candidate.get("unavailable_reason")
        if not candidate["enabled"]:
            reason = "disabled"
        ref = candidate["harness_profile_id" if agent else "provider_connection_id"]
        resource = (
            session.get(HarnessProfile, ref) if agent else session.get(ProviderConnection, ref)
        )
        try:
            validate_parameters(candidate["params"])
        except (ValueError, TypeError):
            report.add_error(
                ValidationIssue(
                    "model_params_invalid",
                    "Неподдержанные параметры модели",
                    node_id,
                    details={"member_id": candidate["id"]},
                )
            )
        row["capabilities"] = {
            "status": "unverified",
            "context_window": "unknown",
            "response_format": "unverified",
            "requested_response_format": config.get("response_format", "text"),
            "budget_telemetry": "unknown",
            "permissions": "unverified",
        }
        if resource is None:
            reason = reason or "missing"
        elif resource.archived_at is not None:
            reason = reason or "archived"
        elif isinstance(resource, HarnessProfile):
            if resource.executable_path and shutil.which(resource.executable_path) is None:
                reason = reason or "executable_unavailable"
            row["catalog"] = {
                "fetched_at": resource.catalog_fetched_at,
                "ttl_seconds": resource.catalog_ttl_seconds,
                "availability": "unverified",
            }
            if resource.harness_kind in {"opencode", "codex", "antigravity"}:
                from agents_ide.domain.harness_settings import effective_settings
                from agents_ide.engine import antigravity_runtime, codex_runtime, opencode_runtime

                settings = effective_settings(
                    resource.harness_kind, json.loads(resource.settings_json), config
                )
                row["capabilities"]["permissions"] = settings.get("permission_mode", "unverified")
                row["capabilities"]["auto_approve"] = settings.get("auto_approve", False)
                if candidate["enabled"] and report.preview.get("execution_mode") == "real":
                    try:
                        if resource.harness_kind == "codex":
                            codex_runtime.validate_settings(settings, execution=True)
                        elif resource.harness_kind == "opencode":
                            opencode_runtime.validate_settings(settings, execution=True)
                        elif resource.harness_kind == "antigravity":
                            antigravity_runtime.validate_settings(settings, execution=True)
                        from agents_ide.adapters.model_catalog import parameters_for
                        from agents_ide.services.harness import (
                            current_model_metadata,
                            model_catalog_is_verified,
                        )

                        metadata = current_model_metadata(resource)
                        if candidate["params"] and candidate["model_id"] not in metadata:
                            if model_catalog_is_verified(resource) and candidate[
                                "model_id"
                            ] not in json.loads(resource.catalog_models_json or "[]"):
                                raise AppError(
                                    "harness_model_unavailable",
                                    f"Модель {candidate['model_id']} отсутствует в проверенном "
                                    f"каталоге {resource.name}. "
                                    "Если каталог устарел, обновите его. "
                                    "Если модель по-прежнему отсутствует, выберите актуальный ID "
                                    "в настройках группы моделей или узла шаблона.",
                                    422,
                                )
                            raise AppError(
                                "harness_catalog_unverified",
                                "Обновите каталог моделей: настройки harness изменились "
                                "или модель ещё не проверена",
                                422,
                            )
                        parameters_for(
                            resource.harness_kind,
                            candidate["model_id"],
                            candidate["params"],
                            metadata,
                        )
                        if candidate["model_id"] in metadata:
                            row["capabilities"].update(
                                metadata[candidate["model_id"]], status="catalog_verified"
                            )
                    except AppError as exc:
                        report.add_error(
                            ValidationIssue(
                                exc.code,
                                exc.message,
                                node_id,
                                details={
                                    "member_id": candidate["id"],
                                    "harness_profile_id": resource.id,
                                    "model_id": candidate["model_id"],
                                },
                            )
                        )
            row["destination"] = {
                "kind": "harness",
                "profile_id": resource.id,
                "harness_kind": resource.harness_kind,
                "provider_destination": "unknown",
            }
        else:
            row["destination"] = {
                "kind": "llm",
                "connection_id": resource.id,
                "base_url": resource.base_url,
            }
            row["catalog"] = {
                "fetched_at": resource.catalog_fetched_at,
                "ttl_seconds": resource.catalog_ttl_seconds,
                "availability": "unverified",
            }
            if resource.secret_reference and candidate["enabled"]:
                store = session.info.get("secret_store")
                if store is not None:
                    try:
                        store.get(resource.secret_reference)
                    except AppError:
                        reason = reason or "secret_unavailable"
                else:
                    reason = reason or "secret_unavailable"
        if reason is None and candidate["enabled"]:
            usable += 1
        row["status"] = (
            "configured"
            if reason is None
            else "disabled"
            if reason == "disabled"
            else "unavailable"
        )
        row["reason"] = reason
        row["budget"] = configuration["limit_overrides"]
        # Secret reference itself is internal snapshot data, never a preflight destination.
        row.pop("secret_reference", None)
        rows.append(row)
        if "destination" in row:
            report.preview["data_destinations"].append(
                {"node_id": node_id, "member_id": row["id"], **row["destination"]}
            )
        if reason and candidate["enabled"]:
            report.add_warning(
                ValidationIssue(
                    "model_group_candidate_unavailable",
                    "Кандидат недоступен",
                    node_id,
                    details={"member_id": row["id"], "reason": reason},
                )
            )
    report.preview["candidates"][node_id] = rows
    if not usable:
        report.add_error(
            ValidationIssue(
                "model_group_unavailable" if config.get("model_group_id") else "model_unavailable",
                "Нет доступных настроенных кандидатов",
                node_id,
            )
        )
    else:
        report.add_warning(
            ValidationIssue(
                "capabilities_unverified",
                "Возможности модели требуют проверки адаптером перед dispatch",
                node_id,
            )
        )
