"""A chat message can repair a moved native installation and retry only its stage."""

import json
from copy import deepcopy

import pytest
from sqlalchemy import select
from test_assistance_configuration_repair import blocked as blocked
from test_stage5_review import run_now

from agents_ide.adapters.base import ExternalOutcome, LLMResult
from agents_ide.adapters.model_catalog import CatalogModels
from agents_ide.domain.common import to_json
from agents_ide.engine import codex_runtime
from agents_ide.engine.run_configuration import effective_snapshot
from agents_ide.persistence.models import CommandJournal, HarnessProfile, Run, StepExecution
from agents_ide.services import assistance, harness_discovery

pytestmark = pytest.mark.parametrize("blocked", ["AgentTask"], indirect=True)


@pytest.fixture
def repair_chat(blocked, authenticated, tmp_path, monkeypatch):
    run, factory, _ = blocked
    client, headers = authenticated
    old = str(tmp_path / "removed-codex.exe")
    binary = tmp_path / "updated-codex.exe"
    binary.touch()
    binary.chmod(0o755)
    with factory.begin() as session:
        row = session.get(Run, run["id"])
        profile = session.scalar(select(HarnessProfile))
        profile.executable_path = old
        dependencies = deepcopy(effective_snapshot(row)["dependencies"])
        dependencies["harness_profiles"][profile.id]["executable_path"] = old
        runtime = json.loads(row.runtime_json)
        runtime["template_configuration"] = {
            "execution_mode": "real",
            "dependencies": dependencies,
        }
        row.runtime_json = to_json(runtime)
        profile_id = profile.id
        original = row.snapshot_json
    monkeypatch.setattr(harness_discovery, "discover_executables", lambda: {"codex": str(binary)})
    probes = []

    def probe(executable, *_):
        probes.append(executable)
        return "updated", CatalogModels({"old-model": {"source": "native_catalog"}})

    monkeypatch.setattr(codex_runtime, "probe_executable", probe)
    connection = client.post(
        "/api/connections",
        headers=headers,
        json={
            "name": "Assistant",
            "base_url": "http://127.0.0.1:9/v1",
            "manual_models": ["assistant"],
        },
    ).json()
    payload = {
        "target": {"zone": "runs", "project_id": run["project_id"]},
        "connection_id": connection["id"],
        "model_id": "assistant",
        "message": "Исправь это сам",
    }
    requests = []
    reply = {
        "content": "Предполагаемый ответ модели не является результатом выполнения.",
        "action": "repair_harness_installation",
        "run_id": run["id"],
    }

    def model_answer(self, request):
        requests.append(request)
        return LLMResult(ExternalOutcome.SUCCEEDED, json.dumps(reply), None, None)

    monkeypatch.setattr(assistance.HttpLLMAdapter, "run", model_answer)
    return run, factory, payload, reply, requests, probes, profile_id, binary, original


def ask(authenticated, payload):
    client, headers = authenticated
    return client.post("/api/assistance/messages", headers=headers, json=payload)


@pytest.mark.parametrize("profile_already_fixed", [False, True])
def test_message_repairs_native_path_and_pinned_stage(
    repair_chat, authenticated, settings, profile_already_fixed
):
    run, factory, payload, _, requests, probes, profile_id, binary, original = repair_chat
    if profile_already_fixed:
        with factory.begin() as session:
            session.get(HarnessProfile, profile_id).executable_path = str(binary)
    response = ask(authenticated, payload)
    assert response.status_code == 200, response.text
    body = response.json()
    assert [action["tool"] for action in body["actions"]] == ["repair_harness_installation"]
    assert "Обновил сохранённый путь" in body["content"]
    assert "Предполагаемый ответ" not in body["content"]
    assert probes == [str(binary)]
    assert requests[0].response_format == "json"
    assert requests[0].context_package["available_actions"] == [run["id"]]
    tool = next(
        tool
        for tool in requests[0].context_package["evidence"]["tools"]
        if tool["name"] == "repair_harness_installation"
    )
    assert tool["invocation"] == "message" and not tool["requires_confirmation"]
    with factory() as session:
        row = session.get(Run, run["id"])
        assert row.state == "queued"
        assert row.snapshot_json == original
        dependencies = effective_snapshot(row)["dependencies"]
        assert dependencies["harness_profiles"][profile_id]["executable_path"] == str(binary)
        assert dependencies["nodes"]["agenttask_3"]["model"] == "old-model"
        assert session.get(HarnessProfile, profile_id).settings_json == to_json(
            {"permission_mode": "read_only"}
        )
        assert len(list(session.scalars(select(CommandJournal)))) == 1
    assert run_now(run, factory, settings).final_state == "completed"
    with factory() as session:
        prefix = list(
            session.scalars(select(StepExecution).where(StepExecution.node_id == "prefix"))
        )
        assert len(prefix) == 1 and prefix[0].status == "succeeded"
    assert not body["context"]["tools"]


def test_explanation_does_not_execute_a_repair(repair_chat, authenticated):
    run, factory, payload, reply, requests, probes, *_ = repair_chat
    payload["message"] = "Объясни и предложи решение"
    reply.update(action="none", run_id=None, content="После обновления старый файл отсутствует.")
    response = ask(authenticated, payload)
    assert response.status_code == 200, response.text
    assert response.json()["actions"] == []
    assert response.json()["content"] == reply["content"]
    assert "ПОСЛЕДНЕЕ сообщение" in requests[0].prompt
    assert "Для просьбы объяснить" in requests[0].prompt
    assert not probes
    with factory() as session:
        assert session.get(Run, run["id"]).state == "waiting_input"
        assert session.scalar(select(CommandJournal)) is None


@pytest.mark.parametrize(
    "failure", ["wrong_run", "extra_path", "malformed", "stale", "permissions"]
)
def test_failed_action_never_claims_success_or_restarts(
    repair_chat, authenticated, monkeypatch, failure
):
    run, factory, payload, reply, _, probes, profile_id, _, _ = repair_chat
    if failure == "wrong_run":
        reply["run_id"] = "another-run"
    elif failure == "extra_path":
        reply["executable_path"] = "untrusted-command"
    elif failure == "permissions":
        with factory.begin() as session:
            session.get(HarnessProfile, profile_id).settings_json = to_json(
                {"permission_mode": "full_access"}
            )
    else:

        def model_answer(self, request):
            if failure == "stale":
                with factory.begin() as session:
                    session.get(Run, run["id"]).state_version += 1
            return LLMResult(
                ExternalOutcome.SUCCEEDED,
                "I fixed everything" if failure == "malformed" else json.dumps(reply),
                None,
                None,
            )

        monkeypatch.setattr(assistance.HttpLLMAdapter, "run", model_answer)
    response = ask(authenticated, payload)
    if failure in {"stale", "permissions"}:
        assert response.status_code == 200, response.text
        assert "Повтор этапа не выполнен" in response.json()["content"]
        assert not response.json()["actions"]
    else:
        assert response.status_code in {422, 502}, response.text
    if failure != "permissions":
        assert not probes
    with factory() as session:
        assert session.get(Run, run["id"]).state == "waiting_input"
        assert session.scalar(select(CommandJournal)) is None


def test_missing_installation_reports_a_real_failure(repair_chat, authenticated, monkeypatch):
    run, factory, payload, _, _, _, _, binary, _ = repair_chat
    binary.unlink()
    monkeypatch.setattr(harness_discovery, "discover_executables", lambda: {})
    response = ask(authenticated, payload)
    assert response.status_code == 200, response.text
    assert "Повтор этапа не выполнен" in response.json()["content"]
    assert response.json()["actions"] == []
    with factory() as session:
        assert session.get(Run, run["id"]).state == "waiting_input"
        assert session.scalar(select(CommandJournal)) is None
