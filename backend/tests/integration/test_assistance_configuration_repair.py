"""Assistant configuration repairs preserve prior work and validate the reviewed revision."""

import json
from copy import deepcopy

import pytest
from sqlalchemy import select
from test_stage4_review import make_run
from test_stage5_review import run_now

from agents_ide.adapters.base import AdapterError, AgentResult, ExternalOutcome, LLMResult
from agents_ide.adapters.fake import FakeAgentAdapter, FakeLLMAdapter, FakeScenario
from agents_ide.domain.common import to_json
from agents_ide.engine.run_configuration import effective_snapshot
from agents_ide.engine.runner import Runner
from agents_ide.persistence.models import (
    CommandJournal,
    HarnessProfile,
    ProviderConnection,
    Run,
    StepExecution,
)


@pytest.fixture(params=["AgentTask", "LLMRequest"])
def blocked(request, authenticated, tmp_path, settings, monkeypatch):
    kind = request.param
    run, factory = make_run(
        authenticated,
        tmp_path,
        graph={
            "nodes": [
                {"id": "s", "type": "Start"},
                {
                    "id": "prefix",
                    "type": "LLMRequest",
                    "config": {
                        "prompt": "prefix",
                        "connection_id": "CONNECTION",
                        "model": "m",
                    },
                },
                {
                    "id": "agenttask_3",
                    "type": kind,
                    "config": {
                        "prompt": "original",
                        "model": "old-model",
                        **(
                            {"harness_profile_id": "PROFILE"}
                            if kind == "AgentTask"
                            else {"connection_id": "CONNECTION"}
                        ),
                    },
                },
                {"id": "e", "type": "End"},
            ],
            "edges": [
                {"from": a, "to": b}
                for a, b in [("s", "prefix"), ("prefix", "agenttask_3"), ("agenttask_3", "e")]
            ],
        },
    )
    fake_agent, fake_llm = FakeAgentAdapter(FakeScenario()), FakeLLMAdapter(FakeScenario())

    class Failing:
        def run(self, request):
            if request.model_id == "old-model":
                result = AgentResult if kind == "AgentTask" else LLMResult
                return result(
                    ExternalOutcome.CONFIRMED_FAILURE,
                    "",
                    None,
                    None,
                    error=AdapterError("configuration_invalid", "Unsupported model option", "safe"),
                    no_effect=True,
                )
            return fake_llm.run(request)

    with monkeypatch.context() as failing:
        failing.setattr(Runner, "_build_adapters", lambda *_: (Failing(), Failing()))
        stopped = run_now(run, factory, settings)
    assert stopped.waiting_reason.code == "configuration_invalid"
    monkeypatch.setattr(Runner, "_build_adapters", lambda *_: (fake_agent, fake_llm))
    return run, factory, kind


def review(authenticated, run, config=None):
    client, headers = authenticated
    response = client.post(
        f"/api/assistance/runs/{run['id']}/configuration-review",
        headers=headers,
        json={"config": config},
    )
    assert response.status_code == 200, response.text
    return response.json()


def selection(run, checked):
    return {
        "tool": "repair_stage_configuration",
        "target": {"zone": "runs", "project_id": run["project_id"]},
        "run_id": run["id"],
        "comparison_id": checked["comparison_id"],
        "expected_state_version": checked["state_version"],
        "acknowledge_risk": True,
        "confirm_resume": True,
        "configuration_repair": {
            "node_id": checked["node_id"],
            "execution_id": checked["execution_id"],
            "config": checked["config"],
        },
    }


def apply(authenticated, body):
    client, headers = authenticated
    return client.post("/api/assistance/tools/execute", headers=headers, json=body)


def test_repair_retries_only_failed_stage_and_is_idempotent(blocked, authenticated, settings):
    run, factory, kind = blocked
    client, headers = authenticated
    context = client.get(
        "/api/assistance/context",
        headers=headers,
        params={"zone": "runs", "project_id": run["project_id"]},
    ).json()
    assert "repair_stage_configuration" in [tool["name"] for tool in context["tools"]]
    initial = review(authenticated, run)
    config = {**initial["config"], "model": "fixed-model", "prompt": "corrected"}
    checked = review(authenticated, run, config)
    assert checked["can_apply"], checked
    with factory() as session:
        before = session.get(Run, run["id"]).snapshot_json
        prefix = session.scalar(select(StepExecution).where(StepExecution.node_id == "prefix")).id
    body = selection(run, checked)
    response = apply(authenticated, body)
    assert response.status_code == 200, response.text
    assert apply(authenticated, body).json() == response.json()
    with factory() as session:
        row = session.get(Run, run["id"])
        assert row.snapshot_json == before
        assert row.state == "queued"
        updated = effective_snapshot(row)
        assert updated["dependencies"]["nodes"]["agenttask_3"]["model"] == "fixed-model"
        assert (
            updated["dependencies"]["nodes"]["prefix"]
            == json.loads(before)["dependencies"]["nodes"]["prefix"]
        )
        assert session.get(StepExecution, prefix).status == "succeeded"
        assert len(list(session.scalars(select(CommandJournal)))) == 1
    assert run_now(run, factory, settings).final_state == "completed"
    with factory() as session:
        assert (
            len(
                list(
                    session.scalars(select(StepExecution).where(StepExecution.node_id == "prefix"))
                )
            )
            == 1
        )
        assert (
            len(
                list(
                    session.scalars(
                        select(StepExecution).where(StepExecution.node_id == "agenttask_3")
                    )
                )
            )
            == 2
        )


def test_invalid_config_is_not_applied(blocked, authenticated):
    run, factory, _ = blocked
    initial = review(authenticated, run)
    checked = review(
        authenticated, run, {**initial["config"], "params": {"temperature": "invalid"}}
    )
    assert not checked["can_apply"] and checked["errors"]
    response = apply(authenticated, selection(run, checked))
    assert response.status_code == 409
    with factory() as session:
        assert session.get(Run, run["id"]).state == "waiting_input"
        assert session.scalar(select(CommandJournal)) is None


def test_resource_change_invalidates_review(blocked, authenticated):
    run, factory, kind = blocked
    checked = review(authenticated, run)
    with factory() as session:
        resource = session.scalar(
            select(HarnessProfile if kind == "AgentTask" else ProviderConnection)
        )
        resource.version += 1
        session.commit()
    response = apply(authenticated, selection(run, checked))
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "configuration_repair_stale"


@pytest.mark.parametrize(
    "mutation", ["config", "target", "execution", "plan_check", "imported", "process"]
)
def test_repair_rejects_unreviewed_or_unsafe_change(blocked, authenticated, monkeypatch, mutation):
    run, factory, _ = blocked
    checked = review(authenticated, run)
    body = selection(run, checked)
    if mutation == "config":
        body["configuration_repair"]["config"]["prompt"] = "unreviewed"
    elif mutation == "target":
        body["target"]["project_id"] = "another-project"
    elif mutation == "execution":
        body["configuration_repair"]["execution_id"] = "another-execution"
    elif mutation == "plan_check":
        config = deepcopy(checked["config"])
        config["plan_check"] = True
        checked = review(authenticated, run, config)
        assert not checked["can_apply"]
        body = selection(run, checked)
    elif mutation == "imported":
        with factory() as session:
            row = session.get(Run, run["id"])
            runtime = json.loads(row.runtime_json)
            runtime["template_configuration"] = {"origin": "imported"}
            row.runtime_json = to_json(runtime)
            session.commit()
    elif mutation == "process":
        monkeypatch.setattr(
            "agents_ide.worker.processes.stored_processes_stopped", lambda *_: False
        )
    response = apply(authenticated, body)
    assert response.status_code in {409, 422}, response.text
    with factory() as session:
        assert session.get(Run, run["id"]).state == "waiting_input"
        assert session.scalar(select(CommandJournal)) is None
