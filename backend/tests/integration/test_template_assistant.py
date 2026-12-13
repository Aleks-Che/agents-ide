"""Exercise the authenticated editor API with deterministic provider responses."""

import copy
import json

import pytest

from agents_ide.adapters.base import ExternalOutcome, LLMResult
from agents_ide.domain.schemas import PipelineDraft
from agents_ide.services import template_assistant


@pytest.fixture
def editor(authenticated):
    client, headers = authenticated
    template = client.post("/api/templates", headers=headers, json={"name": "AI draft"}).json()
    connection = client.post(
        "/api/connections",
        headers=headers,
        json={
            "name": "Writer",
            "provider_kind": "openai_compatible",
            "base_url": "http://127.0.0.1:9999/v1",
            "manual_models": ["writer"],
        },
    ).json()
    payload = {
        "connection_id": connection["id"],
        "model_id": "writer",
        "expected_version": template["version"],
        "document": template["draft"],
        "message": "Создай процесс написания текста",
    }
    url = f"/api/assistance/templates/{template['id']}/messages"
    return client, headers, template, payload, url


def document(payload):
    return {
        "settings": {},
        "graph": {
            "nodes": [
                {"id": "start", "type": "Start", "position": {"x": 0, "y": 0}},
                {
                    "id": "write",
                    "type": "LLMRequest",
                    "label": "Написать текст",
                    "position": {"x": 300, "y": 0},
                    "config": {
                        "prompt": "Напиши текст по теме: {{ inputs.task }}",
                        "model_selection": {
                            "kind": "direct",
                            "provider_connection_id": payload["connection_id"],
                            "model_id": "writer",
                        },
                    },
                },
                {"id": "end", "type": "End", "position": {"x": 600, "y": 0}},
            ],
            "edges": [
                {"source": "start", "target": "write"},
                {"source": "write", "target": "end"},
            ],
            "input_schema": {"type": "object", "properties": {"task": {"type": "string"}}},
        },
        "inputs": {"task": "Новости команды"},
    }


def provider(monkeypatch, replies):
    calls = []

    def run(self, request):
        # Copy so later repair context cannot mutate the earlier captured request.
        calls.append(copy.deepcopy(request))
        reply = replies[min(len(calls) - 1, len(replies) - 1)]
        raw = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
        return LLMResult(ExternalOutcome.SUCCEEDED, raw, None, None)

    monkeypatch.setattr(template_assistant.HttpLLMAdapter, "run", run)
    return calls


def test_create_edit_and_explain_use_current_draft_without_saving(editor, monkeypatch):
    client, headers, template, payload, url = editor
    draft = document(payload)
    calls = provider(
        monkeypatch, [{"content": "Добавлен этап написания текста.", "document": draft}]
    )
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["document"]["graph"] == draft["graph"]
    assert answer["document"]["required_features"]
    assert calls[0].role == "template_designer"
    context = calls[0].context_package
    assert context["current_document"]["graph"] == {}
    assert context["resources"]["llm_models"][0]["connection_id"] == payload["connection_id"]
    assert "base_url" not in json.dumps(context)
    assert "secret_reference" not in json.dumps(context)
    assert "Condition" in context["node_catalog"]["nodes"]
    assert "response_schema" in context
    assert "диагностики запусков" in calls[0].prompt
    # Generation has no persistent write or execution side effects.
    assert client.get(f"/api/templates/{template['id']}").json() == template
    assert client.get(f"/api/templates/{template['id']}/versions").json() == []

    manual = answer["document"]
    manual["graph"]["nodes"][1]["label"] = "Ручное название"
    payload.update(
        document=manual,
        message="Сделай текст короче",
        history=[
            {"role": "user", "content": payload["message"]},
            {"role": "assistant", "content": answer["content"]},
        ],
    )
    revised = copy.deepcopy(manual)
    revised["graph"]["nodes"][1]["config"]["prompt"] = "Напиши коротко: {{ inputs.task }}"
    calls = provider(monkeypatch, [{"content": "Сокращён текст.", "document": revised}])
    result = client.post(url, json=payload, headers=headers)
    assert result.status_code == 200, result.text
    assert calls[0].context_package["current_document"] == PipelineDraft.model_validate(
        manual
    ).model_dump(mode="json", exclude_none=True)
    assert calls[0].context_package["history"] == payload["history"]
    assert result.json()["document"]["graph"]["nodes"][1]["label"] == "Ручное название"

    provider(
        monkeypatch, [{"content": "Какую аудиторию должен учитывать текст?", "document": None}]
    )
    result = client.post(url, json=payload, headers=headers)
    assert result.status_code == 200
    assert result.json()["document"] is None


def test_context_preserves_generation_settings_and_schema(editor, monkeypatch):
    client, headers, _, payload, url = editor
    draft = document(payload)
    draft["graph"]["nodes"][1]["config"]["params"] = {"max_tokens": 2048}
    payload["document"] = draft
    calls = provider(
        monkeypatch, [{"content": "<think>private</think>Объяснение", "document": None}]
    )
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "Объяснение"
    context = calls[0].context_package
    assert (
        context["current_document"]["graph"]["nodes"][1]["config"]["params"]["max_tokens"] == 2048
    )
    assert (
        context["response_schema"] == template_assistant.TemplateAssistantReply.model_json_schema()
    )


@pytest.mark.parametrize("bad", ["not json", {"content": "Готово", "document": {"graph": {}}}])
def test_repairs_invalid_output_before_returning_a_document(editor, monkeypatch, bad):
    client, headers, _, payload, url = editor
    good = {"content": "Создан процесс.", "document": document(payload)}
    calls = provider(monkeypatch, [bad, good])
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 200, response.text
    assert len(calls) == 2
    assert calls[1].context_package["repair"]["errors"]
    assert (
        calls[1].context_package["current_document"] == calls[0].context_package["current_document"]
    )


@pytest.mark.parametrize("invalid_kind", ["unknown_resource", "unbounded_loop", "missing_edge"])
def test_invalid_graph_never_reaches_editor(editor, monkeypatch, invalid_kind):
    client, headers, template, payload, url = editor
    draft = document(payload)
    if invalid_kind == "unknown_resource":
        draft["graph"]["nodes"][1]["config"]["model_selection"]["provider_connection_id"] = (
            "missing"
        )
    elif invalid_kind == "unbounded_loop":
        draft["graph"]["edges"][1]["target"] = "write"
    else:
        draft["graph"]["edges"].pop()
    calls = provider(monkeypatch, [{"content": "Готово", "document": draft}])
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 502, response.text
    assert response.json()["code"] == "template_assistant_invalid_result"
    assert len(calls) == 3
    assert "document" not in response.json()
    assert client.get(f"/api/templates/{template['id']}").json() == template


def test_version_conflicts_and_read_only_templates_do_not_call_provider(editor, monkeypatch):
    client, headers, template, payload, url = editor
    calls = provider(monkeypatch, [])
    response = client.post(url, json={**payload, "expected_version": 99}, headers=headers)
    assert response.status_code == 409
    with client.app.state.session_factory.begin() as session:
        row = session.get(template_assistant.PipelineTemplate, template["id"])
        row.kind = "system"
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 409
    assert response.json()["code"] == "template_read_only"
    assert not calls


def test_concurrent_save_during_generation_is_detected(editor, monkeypatch):
    client, headers, template, payload, url = editor

    def run(self, request):
        with client.app.state.session_factory.begin() as session:
            row = session.get(template_assistant.PipelineTemplate, template["id"])
            row.version += 1
        return LLMResult(
            ExternalOutcome.SUCCEEDED,
            json.dumps({"content": "Готово", "document": document(payload)}),
            None,
            None,
        )

    monkeypatch.setattr(template_assistant.HttpLLMAdapter, "run", run)
    response = client.post(url, json=payload, headers=headers)
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "version_conflict"


def test_builds_review_branch_with_a_bounded_repair_cycle(editor, monkeypatch):
    client, headers, _, payload, url = editor
    draft = document(payload)
    review = copy.deepcopy(draft["graph"]["nodes"][1])
    review.update(id="review", label="Проверить текст")
    review["config"].update(
        prompt="Проверь текст: {{ steps.write.latest.validated_result.text }}",
        response_format="json",
        output_schema={
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
        },
    )
    draft["graph"]["nodes"].extend(
        [
            review,
            {
                "id": "check",
                "type": "Condition",
                "expression": {"op": "ref", "path": "steps.review.latest.validated_result.ok"},
            },
        ]
    )
    draft["graph"]["edges"] = [
        {"source": "start", "target": "write"},
        {"source": "write", "target": "review"},
        {"source": "review", "target": "check"},
        {"source": "check", "target": "end", "when": "true"},
        {"source": "check", "target": "end", "when": "unknown"},
        {
            "source": "check",
            "target": "write",
            "when": "false",
            "loop": {"id": "repair", "max_iterations": 3},
        },
    ]
    provider(
        monkeypatch,
        [{"content": "Добавлена проверка с тремя попытками исправления.", "document": draft}],
    )
    result = client.post(url, json=payload, headers=headers)
    assert result.status_code == 200, result.text
    assert "bounded_loops" in result.json()["document"]["required_features"]


def test_partial_document_cannot_silently_erase_inputs_or_settings(editor, monkeypatch):
    client, headers, template, payload, url = editor
    partial = document(payload)
    del partial["settings"]
    del partial["inputs"]
    provider(monkeypatch, [{"content": "Готово", "document": partial}])
    result = client.post(url, json=payload, headers=headers)
    assert result.status_code == 502
    assert client.get(f"/api/templates/{template['id']}").json() == template


def test_csrf_auth_and_unavailable_model(editor, monkeypatch):
    client, headers, _, payload, url = editor
    calls = provider(monkeypatch, [])
    response = client.post(url, json={**payload, "model_id": "unknown"}, headers=headers)
    assert response.status_code == 422
    assert client.post(url, json=payload).status_code == 403
    client.cookies.clear()
    assert client.post(url, json=payload, headers=headers).status_code == 401
    assert not calls
