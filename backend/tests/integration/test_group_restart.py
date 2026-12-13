"""Explicit group restart decisions retain the stage and its attempt history."""

import json

import pytest
from sqlalchemy import select
from test_stage5_review import command
from test_stage9_selection_summary import _execute, _review_run, _summary

from agents_ide.persistence.models import Run, StepAttempt, StepExecution


def exhausted_run(authenticated, tmp_path, settings, kind="llm"):
    run, group = _review_run(
        authenticated,
        tmp_path / "workspace",
        kind=kind,
        responses=[
            {
                "node_id": "first",
                "attempt_index": index,
                "outcome": "unavailable",
                "error_code": f"quota_{index}",
                "retry_safety": "safe",
                "no_effect": True,
            }
            for index in (1, 2)
        ],
    )
    assert _execute(authenticated[0], run, settings).waiting_reason.code == "model_group_exhausted"
    return run, group


@pytest.mark.parametrize("kind", ["agent", "llm"])
@pytest.mark.parametrize("paused", [False, True])
def test_saved_group_restart_starts_one_round_in_same_stage(
    authenticated, tmp_path, settings, kind, paused
):
    client, _ = authenticated
    run, _ = exhausted_run(authenticated, tmp_path, settings, kind)
    if paused:
        assert command(authenticated, run, "pause").status_code == 200
    before = client.get(f"/api/runs/{run['id']}").json()
    summary = _summary(client, run)
    with client.app.state.session_factory() as session:
        execution_id = session.get(Run, run["id"]).current_execution_id
    for _ in range(2):
        response = command(authenticated, run, "resolve", {"restart_group": True})
        assert response.status_code == 200, response.text
    saved = client.get(f"/api/runs/{run['id']}").json()
    assert saved["state"] == before["state"]
    assert saved["runtime"] == {
        **before["runtime"],
        "pending_group_restart": {"execution_id": execution_id},
    }
    assert _summary(client, run) == summary
    response = command(authenticated, run, "resume")
    assert response.status_code == 200, response.text
    assert _summary(client, run)["visit"]["selection_round"] == 1
    assert _execute(client, run, settings).final_state == "completed"
    after = client.get(f"/api/runs/{run['id']}").json()
    assert "pending_group_restart" not in after["runtime"]
    assert after["runtime"]["external_calls"] == 4
    assert after["snapshot_hash"] == run["snapshot_hash"]
    with client.app.state.session_factory() as session:
        executions = list(
            session.scalars(select(StepExecution).where(StepExecution.node_id == "first"))
        )
        assert len(executions) == 1 and executions[0].id == execution_id
        attempts = list(
            session.scalars(
                select(StepAttempt)
                .where(StepAttempt.execution_id == execution_id)
                .order_by(StepAttempt.started_at)
            )
        )
        assert [json.loads(a.selection_json)["model_id"] for a in attempts] == [
            "alpha",
            "beta",
            "alpha",
        ]
        assert [a.status for a in attempts] == ["failed", "failed", "succeeded"]
    assert _summary(client, run)["nodes"][1]["visit"]["selection_round"] == 0


def test_group_restart_checks_current_availability_before_resume(authenticated, tmp_path, settings):
    client, headers = authenticated
    run, group = exhausted_run(authenticated, tmp_path, settings)
    assert command(authenticated, run, "resolve", {"restart_group": True}).status_code == 200
    archived = client.post(
        f"/api/model_groups/{group['id']}/archive",
        headers=headers,
        params={"expected_revision": group["revision"]},
    )
    assert archived.status_code == 200, archived.text
    response = command(authenticated, run, "resume")
    assert response.status_code == 409, response.text
    current = client.get(f"/api/runs/{run['id']}").json()
    assert current["state"] == "waiting_input"
    assert current["runtime"]["selection_round"] == 0
    assert current["runtime"]["external_calls"] == 2
    assert current["runtime"]["pending_group_restart"]


@pytest.mark.parametrize(
    "payload",
    [
        {"restart_group": False},
        {"restart_group": "true"},
        {"restart_group": True, "data": {"extra": True}},
        {"restart_group": True, "agent_recovery": {}},
    ],
)
def test_group_restart_rejects_invalid_decisions(authenticated, tmp_path, settings, payload):
    client, _ = authenticated
    run, _ = exhausted_run(authenticated, tmp_path, settings)
    before = client.get(f"/api/runs/{run['id']}").json()["runtime"]
    response = command(authenticated, run, "resolve", payload)
    assert response.status_code == 422, response.text
    assert client.get(f"/api/runs/{run['id']}").json()["runtime"] == before


def test_group_restart_cannot_resolve_unknown_effects(authenticated, tmp_path, settings):
    client, _ = authenticated
    run, _ = _review_run(
        authenticated,
        tmp_path / "workspace",
        responses=[{"node_id": "first", "attempt_index": 1, "outcome": "unknown"}],
    )
    assert _execute(client, run, settings).waiting_reason.code == "unknown_external_result"
    response = command(authenticated, run, "resolve", {"restart_group": True})
    assert response.status_code == 422, response.text
    assert command(authenticated, run, "resume").status_code == 409
