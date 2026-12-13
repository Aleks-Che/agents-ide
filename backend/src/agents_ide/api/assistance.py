from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from agents_ide.api.deps import get_secret_store, get_session, get_settings
from agents_ide.config import Settings
from agents_ide.security.secrets import SecretStore
from agents_ide.services import assistance, template_assistant
from agents_ide.services.assistance_catalog import AssistanceGuide, AssistanceTarget, catalog
from agents_ide.services.assistance_suggestions import (
    AssistanceSuggestions,
    SuggestionsRequest,
    generate,
)
from agents_ide.services.assistance_tools import (
    AssistanceToolRequest,
    AssistanceToolResult,
    execute,
)
from agents_ide.services.commit_connection import CommitConnectionReview, review_connection
from agents_ide.services.configuration_repair import (
    ConfigurationRepairDraft,
    ConfigurationRepairReview,
    review_configuration,
)

router = APIRouter(prefix="/api/assistance", tags=["assistance"])
SessionDep = Annotated[Session, Depends(get_session, scope="function")]
SettingsDep = Annotated[Settings, Depends(get_settings)]


@router.post(
    "/templates/{template_id}/messages", response_model=template_assistant.TemplateAssistantAnswer
)
def template_assistant_message(
    template_id: str,
    session: SessionDep,
    secrets: Annotated[SecretStore, Depends(get_secret_store)],
    payload: template_assistant.TemplateAssistantRequest,
) -> template_assistant.TemplateAssistantAnswer:
    return template_assistant.answer(session, secrets, template_id, payload)


@router.get("/catalog", response_model=list[AssistanceGuide])
def assistance_catalog() -> list[AssistanceGuide]:
    return catalog()


@router.get("/models", response_model=list[assistance.AssistanceModel])
def assistance_models(session: SessionDep) -> list[assistance.AssistanceModel]:
    return assistance.models(session)


@router.get("/context", response_model=assistance.AssistanceContext)
def assistance_context(
    session: SessionDep, settings: SettingsDep, target: Annotated[AssistanceTarget, Query()]
) -> assistance.AssistanceContext:
    return assistance.collect_context(session, settings, target)


@router.post("/messages", response_model=assistance.AssistanceAnswer)
def assistance_message(
    session: SessionDep,
    settings: SettingsDep,
    secrets: Annotated[SecretStore, Depends(get_secret_store)],
    payload: assistance.AssistanceMessage,
) -> assistance.AssistanceAnswer:
    return assistance.answer(session, settings, secrets, payload)


@router.post("/suggestions", response_model=AssistanceSuggestions)
def assistance_suggestions(
    session: SessionDep,
    settings: SettingsDep,
    secrets: Annotated[SecretStore, Depends(get_secret_store)],
    payload: SuggestionsRequest,
) -> AssistanceSuggestions:
    return generate(session, settings, secrets, payload)


@router.post("/tools/execute", response_model=AssistanceToolResult)
def assistance_tool(session: SessionDep, payload: AssistanceToolRequest) -> AssistanceToolResult:
    return execute(session, payload)


@router.get("/runs/{run_id}/commit-connection", response_model=CommitConnectionReview)
def assistance_commit_connection(session: SessionDep, run_id: str) -> CommitConnectionReview:
    return review_connection(session, run_id)


@router.post("/runs/{run_id}/configuration-review", response_model=ConfigurationRepairReview)
def assistance_configuration_review(
    session: SessionDep, run_id: str, payload: ConfigurationRepairDraft
) -> ConfigurationRepairReview:
    return review_configuration(session, run_id, payload)
