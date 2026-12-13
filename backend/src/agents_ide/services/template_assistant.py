"""Generate validated editor drafts. Never save templates or execute their nodes."""

from __future__ import annotations

import json
import time
from typing import Annotated, Any

from pydantic import Field, StringConstraints, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from agents_ide.adapters.base import LLMAdapterRequest
from agents_ide.adapters.llm_http import HttpLLMAdapter
from agents_ide.domain.graph_schema import node_schemas, required_features_for
from agents_ide.domain.graph_validation import validate_with_session
from agents_ide.domain.schemas import ApiModel, ApiOutput, PipelineDraft, SettingsOverrides
from agents_ide.domain.template_assistant_prompt import TEMPLATE_ASSISTANT_PROMPT
from agents_ide.engine.json_response import parse_json_response, strip_leading_thinking
from agents_ide.errors import AppError
from agents_ide.logging import SENSITIVE, redact
from agents_ide.persistence.models import HarnessProfile, ModelGroup, PipelineTemplate
from agents_ide.security.secrets import SecretStore
from agents_ide.services.assistance import (
    AssistanceProviderSelection,
    AssistanceTurn,
    model_provider,
    models,
)
from agents_ide.services.mapping import get_or_404


class TemplateAssistantRequest(AssistanceProviderSelection):
    expected_version: int = Field(ge=1)
    document: PipelineDraft
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
    history: list[AssistanceTurn] = Field(default_factory=list, max_length=12)


class GeneratedTemplate(PipelineDraft):
    # Omitted fields must be repaired, never silently erase the editor's settings or inputs.
    graph: dict[str, Any]
    inputs: dict[str, Any]
    settings: SettingsOverrides


class TemplateAssistantReply(ApiModel):
    content: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=12000)
    ]
    document: GeneratedTemplate | None


class TemplateAssistantAnswer(ApiOutput):
    content: str
    document: PipelineDraft | None


def _check_template(session: Session, template_id: str, expected_version: int) -> None:
    template = get_or_404(session, PipelineTemplate, template_id)
    if template.kind == "system" or template.archived_at is not None:
        raise AppError(
            "template_read_only",
            "Для работы с помощником откройте редактируемую копию шаблона.",
            409,
        )
    if template.version != expected_version:
        raise AppError(
            "version_conflict",
            "Шаблон изменён в другом окне. Загрузите актуальный шаблон перед новым запросом.",
            409,
        )


def _resources(session: Session) -> dict[str, Any]:
    # Deliberate allowlist: no URLs, credentials, executable paths or process settings.
    return {
        "llm_models": [model.model_dump() for model in models(session)],
        "harnesses": [
            {
                "id": profile.id,
                "name": profile.name,
                "kind": profile.harness_kind,
                "models": json.loads(profile.catalog_models_json or "[]"),
                "default_model": json.loads(profile.settings_json or "{}").get("default_model"),
            }
            for profile in session.scalars(
                select(HarnessProfile).where(HarnessProfile.archived_at.is_(None))
            )
        ],
        "groups": [
            {"id": group.id, "name": group.name, "kind": group.kind}
            for group in session.scalars(select(ModelGroup).where(ModelGroup.archived_at.is_(None)))
            if any(member.enabled for member in group.members)
        ],
    }


def _context_data(value: Any) -> Any:
    """Redact data while retaining numeric generation limits (not credentials)."""
    if isinstance(value, dict):
        return {
            key: item
            if key == "max_tokens" and type(item) is int
            else "[REDACTED]"
            if SENSITIVE.search(key)
            else _context_data(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_context_data(item) for item in value]
    return redact(value)


def answer(
    session: Session, secrets: SecretStore, template_id: str, payload: TemplateAssistantRequest
) -> TemplateAssistantAnswer:
    _check_template(session, template_id, payload.expected_version)
    _, provider = model_provider(session, secrets, payload)
    context = _context_data(
        {
            "current_document": payload.document.model_dump(mode="json", exclude_none=True),
            "resources": _resources(session),
            "history": [turn.model_dump() for turn in payload.history],
            "question": payload.message,
        }
    )
    # These schemas are server-owned specifications, not potentially sensitive user data.
    context["node_catalog"] = node_schemas()
    context["response_schema"] = TemplateAssistantReply.model_json_schema()
    session.commit()  # Do not hold a database transaction while waiting for the provider.
    deadline = time.time() + 180
    for attempt in range(3):
        result = HttpLLMAdapter(timeout_seconds=60, max_response_bytes=1_200_000).run(
            LLMAdapterRequest(
                role="template_designer",
                model_id=payload.model_id,
                prompt=TEMPLATE_ASSISTANT_PROMPT,
                context_package=context,
                params={},
                response_format="json",
                connection=provider,
                deadline_at=deadline,
            )
        )
        if not result.succeeded:
            raise AppError(
                "template_assistant_provider_failed",
                "Не удалось получить ответ модели. Повторите запрос или выберите другую модель.",
                502,
                retryable=True,
            )
        session.expire_all()
        _check_template(session, template_id, payload.expected_version)
        problems: list[dict[str, Any]] = []
        try:
            reply = TemplateAssistantReply.model_validate(
                parse_json_response(result.raw_text, strip_thinking_tags=True, extract_json=True)
            )
            reply.content = strip_leading_thinking(reply.content).strip()
            if not reply.content:
                raise ValueError("Provide a user-facing answer")
            json.dumps(reply.model_dump(mode="json"), allow_nan=False)
            if reply.document is not None:
                document = reply.document
                if document.schema_version != payload.document.schema_version:
                    raise ValueError("Keep the current schema_version")
                document.origin = payload.document.origin
                report = validate_with_session(
                    session, document.graph, inputs=document.inputs, settings=document.settings
                )
                problems = [issue.to_dict() for issue in report.errors]
                if report.ok:
                    document.required_features = required_features_for(document.graph)
            if not problems:
                return TemplateAssistantAnswer(
                    content=redact(reply.content), document=reply.document
                )
        except ValidationError as error:
            problems = [
                dict(item)
                for item in error.errors(
                    include_input=False, include_context=False, include_url=False
                )
            ]
        except (ValueError, TypeError, RecursionError):
            problems = [{"message": "Return one complete JSON object matching response_schema."}]
        session.commit()
        if attempt < 2 and time.time() < deadline:
            context["repair"] = _context_data(
                {
                    "previous_answer": result.raw_text,
                    "errors": problems[:30],
                    "instruction": "Correct these errors. Return the complete response again.",
                }
            )
        else:
            break
    raise AppError(
        "template_assistant_invalid_result",
        "Модель не смогла собрать корректный шаблон. Ваши правки сохранены в редакторе. "
        "Попробуйте уточнить задачу или выбрать другую модель.",
        502,
        retryable=True,
    )
