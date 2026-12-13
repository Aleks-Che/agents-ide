"""A transient Git inspection failure must not permanently block resume."""

import json
from pathlib import Path

import pytest
from sqlalchemy import select
from test_stage5_review import command as run_command
from test_stage8_git_plan import repository as repository_fixture
from test_worktree_runs import WritingAgent, binding_for, claim, start

from agents_ide.adapters.base import AdapterError, AgentResult, ExternalOutcome
from agents_ide.domain import workspace
from agents_ide.engine import artifacts
from agents_ide.engine.runner import Runner
from agents_ide.errors import AppError
from agents_ide.persistence.models import Run, StepAttempt, StepExecution

repository = repository_fixture


@pytest.mark.parametrize("blocker", ["recovered", "unknown_attempt", "other_configuration"])
def test_resume_rechecks_git_in_effective_worktree(
    authenticated, repository, settings, monkeypatch, blocker
):
    project, binding = binding_for(authenticated, repository, commit=False)
    run = start(authenticated, project, binding)
    factory = authenticated[0].app.state.session_factory
    agent = WritingAgent()
    monkeypatch.setattr(Runner, "_build_adapters", lambda *_: (agent, None))
    runner = claim(factory, settings, run)
    check = runner._workspace_check

    def fail_after_agent():
        if agent.paths:
            raise AppError("git_unavailable", "Git inspection failed", 409)
        check()

    with monkeypatch.context() as failed:
        failed.setattr(runner, "_workspace_check", fail_after_agent)
        result = runner.execute(run["id"])
    assert result.final_state == "waiting_input"
    assert result.waiting_reason.details["reason"] == "git_unavailable"
    root = agent.paths[0]
    with factory() as session:
        row = session.get(Run, run["id"])
        snapshot = row.snapshot_json
        attempt = session.scalar(
            select(StepAttempt).join(StepExecution).where(StepExecution.run_id == row.id)
        )
        attempt_id = attempt.id
        if blocker == "unknown_attempt":
            attempt.status = "unknown"
        elif blocker == "other_configuration":
            waiting = json.loads(row.waiting_reason_json)
            waiting["details"]["reason"] = "resource_changed"
            row.waiting_reason_json = json.dumps(waiting)
        session.commit()

    if blocker != "recovered":
        response = run_command(authenticated, run, "resume")
        assert response.status_code == 409
        assert response.json()["code"] == (
            "reconciliation_required" if blocker == "unknown_attempt" else "resolution_required"
        )
        return

    git = workspace._git
    inspected = []

    def unavailable(path, args, **kwargs):
        inspected.append(path)
        if path == root:
            raise AppError("git_unavailable", "Still unavailable", 409)
        return git(path, args, **kwargs)

    with monkeypatch.context() as failed:
        failed.setattr(workspace, "_git", unavailable)
        response = run_command(authenticated, run, "resume")
    assert response.status_code == 409
    assert response.json()["code"] == "git_unavailable"
    assert root in inspected
    assert run_command(authenticated, run, "resume").status_code == 200
    assert claim(factory, settings, run).execute(run["id"]).final_state == "completed"
    assert agent.paths == [root]
    assert (root / "src/a.txt").read_text() == run["id"]
    with factory() as session:
        assert session.get(Run, run["id"]).snapshot_json == snapshot
        assert session.get(StepAttempt, attempt_id).status == "succeeded"


@pytest.mark.parametrize("changed", [False, True])
def test_handoff_retains_valid_proof_when_git_temporarily_unavailable(
    authenticated, repository, settings, monkeypatch, changed
):
    project, binding = binding_for(authenticated, repository, commit=False)
    run = start(authenticated, project, binding)
    factory = authenticated[0].app.state.session_factory

    class InterruptedAgent(WritingAgent):
        interrupted = False

        def run(self, request):
            if not self.interrupted:
                self.interrupted = True
                if changed:
                    (Path(request.workspace_path) / "src/a.txt").write_text("partial edit")
                return AgentResult(
                    ExternalOutcome.UNAVAILABLE,
                    "",
                    None,
                    None,
                    error=AdapterError("transport_closed", "transport_closed"),
                    can_handoff=True,
                )
            return super().run(request)

    agent = InterruptedAgent()
    monkeypatch.setattr(Runner, "_build_adapters", lambda *_: (agent, None))
    candidate_list = Runner._candidate_list

    def two_candidates(self, node):
        candidates = candidate_list(self, node)
        return [*candidates, {**candidates[0], "member_index": 1}]

    monkeypatch.setattr(Runner, "_candidate_list", two_candidates)
    runner = claim(factory, settings, run)
    collect = runner._evidence_package
    check = runner._workspace_check
    before = []

    def missing_proof(session):
        evidence = collect(session)
        if agent.interrupted:
            return {**evidence, "workspace_hash": None}
        before.append(artifacts.compute_hash(artifacts.encode(evidence)))
        return evidence

    def unavailable_after_handoff():
        if agent.interrupted:
            raise AppError("git_unavailable", "Git inspection failed", 409)
        check()

    with monkeypatch.context() as failed:
        failed.setattr(runner, "_evidence_package", missing_proof)
        failed.setattr(runner, "_workspace_check", unavailable_after_handoff)
        result = runner.execute(run["id"])
    assert result.waiting_reason.details["reason"] == "git_unavailable"
    with factory() as session:
        runtime = json.loads(session.get(Run, run["id"]).runtime_json)
        assert runtime["logical_evidence_hash"] == before[-1]
    response = run_command(authenticated, run, "resume")
    assert response.status_code == 200, response.text
    resumed = claim(factory, settings, run).execute(run["id"])
    if changed:
        assert resumed.waiting_reason.code == "external_change_detected"
        assert resumed.waiting_reason.details["reason"] == "evidence_changed_between_candidates"
        assert agent.paths == []
    else:
        assert resumed.final_state == "completed"
        assert len(agent.paths) == 1
