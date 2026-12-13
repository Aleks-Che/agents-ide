"""Durable review notes reach only the requested fresh visit of an actual AgentTask."""

import pytest
from test_stage8_git_plan import repository as repository_fixture
from test_worktree_runs import WritingAgent, binding_for, claim, start

from agents_ide.adapters.base import AgentResult, ExternalOutcome
from agents_ide.engine.runner import Runner

repository = repository_fixture


@pytest.fixture
def paused_review(authenticated, settings, repository, monkeypatch):
    client, headers = authenticated
    project, binding = binding_for(authenticated, repository, commit=False)
    run = start(authenticated, project, binding)
    factory = client.app.state.session_factory
    runner = claim(factory, settings, run)
    controls = runner._controls
    url = f"/api/runs/{run['id']}"
    prompts = []

    class ReviewedAgent(WritingAgent):
        def run(self, request):
            prompts.append(request.prompt)
            if len(prompts) > 1:
                return AgentResult(
                    ExternalOutcome.SUCCEEDED, "corrected", {"output": "corrected"}, None
                )
            return super().run(request)

    agent = ReviewedAgent()
    monkeypatch.setattr(Runner, "_build_adapters", lambda *_: (agent, None))

    def pause_after_edit(**kwargs):
        if runner.runtime.get("next_node_id") == "command":
            state = client.get(url).json()
            client.post(
                url + "/commands",
                headers=headers,
                json={
                    "command_id": "pause",
                    "command_type": "pause",
                    "expected_state_version": state["state_version"],
                },
            ).raise_for_status()
        return controls(**kwargs)

    runner._controls = pause_after_edit
    assert runner.execute(run["id"]).final_state == "paused"
    return url, run, factory, agent.paths[0], prompts


@pytest.mark.parametrize("change_after_submit", [False, True])
def test_draft_replay_stale_snapshot_and_agent_delivery(
    authenticated, paused_review, settings, change_after_submit
):
    client, headers = authenticated
    url, run, factory, root, prompts = paused_review
    (root / ".env").write_text("SECRET=hidden")
    (root / "untracked.txt").write_text("new file\n")
    result = client.get(url + "/review", params={"path": "src/a.txt"})
    assert result.status_code == 200, result.text
    review = result.json()
    assert "untracked.txt" in review["files"] and ".env" not in review["files"]
    assert client.get(url + "/review", params={"path": "../../escape"}).status_code == 409
    new_line = next(line for line in review["file"]["lines"] if line["change"] == "added")
    note = {
        "path": "src/a.txt",
        "fingerprint": review["file"]["fingerprint"],
        "anchor": new_line["anchor"],
        "text": "Исправь название результата",
    }
    draft = {"revision": 0, "notes": [note]}
    invalid = {**note, "anchor": "new:12345"}
    assert (
        client.put(
            url + "/review", headers=headers, json={"revision": 0, "notes": [invalid]}
        ).status_code
        == 409
    )
    assert (
        client.put(
            url + "/review", headers=headers, json={"revision": 0, "notes": [note, note]}
        ).status_code
        == 422
    )
    result = client.put(url + "/review", headers=headers, json=draft)
    assert result.status_code == 200, result.text
    saved = result.json()
    assert client.put(url + "/review", headers=headers, json=draft).json() == saved
    assert client.get(url + "/review").json()["draft"] == saved
    assert (
        client.put(url + "/review", headers=headers, json={"revision": 0, "notes": []}).status_code
        == 409
    )
    (target,) = review["targets"]
    state = client.get(url).json()
    cmd = {
        "command_id": "send-review",
        "command_type": "restart_stage",
        "expected_state_version": state["state_version"],
        "payload": {
            "node_id": target["node_id"],
            "execution_id": target["execution_id"],
            "review_revision": saved["revision"],
        },
    }
    path = root / note["path"]
    original = path.read_bytes()
    path.write_text("changed since review")
    stale = client.post(url + "/commands", headers=headers, json=cmd)
    assert stale.status_code == 409 and stale.json()["code"] == "review_stale", stale.text
    assert client.get(url + "/review").json()["draft"]["submitted_command"] is None
    path.write_bytes(original)
    result = client.post(url + "/commands", headers=headers, json=cmd)
    assert result.status_code == 200, result.text
    assert client.post(url + "/commands", headers=headers, json=cmd).json() == result.json()
    assert client.get(url + "/review").json()["draft"]["submitted_command"] == "send-review"
    if change_after_submit:
        path.write_text("changed after submission")
    result = claim(factory, settings, run).execute(run["id"])
    if change_after_submit:
        assert result.final_state == "waiting_input"
        assert result.waiting_reason.details["details"]["reason"] == "review_stale"
        assert len(prompts) == 1
    else:
        assert result.final_state == "completed", result
        assert len(prompts) == 2
        assert note["text"] not in prompts[0]
        assert prompts[1].count(note["text"]) == 1
        assert note["path"] in prompts[1] and note["anchor"] in prompts[1]


def test_stale_notes_can_be_removed_individually(authenticated, paused_review):
    client, headers = authenticated
    url, _, _, root, _ = paused_review
    (root / "second.txt").write_text("new file")
    notes = []
    for path in ["src/a.txt", "second.txt"]:
        file = client.get(url + "/review", params={"path": path}).json()["file"]
        notes.append({"path": path, "fingerprint": file["fingerprint"], "text": "Исправить"})

    def save(revision, selected):
        response = client.put(
            url + "/review", headers=headers, json={"revision": revision, "notes": selected}
        )
        assert response.status_code == 200, response.text
        return response.json()["revision"]

    revision = save(0, notes)
    for note in notes:
        (root / note["path"]).write_text("updated again")
    revision = save(revision, notes[1:])
    save(revision, [])


def test_review_uses_configured_allowlist_before_worker_starts(authenticated, repository):
    client, _ = authenticated
    project, binding = binding_for(authenticated, repository, mode="project", allowlist=["src/**"])
    run = start(authenticated, project, binding)
    (repository / "README.md").write_text("outside")
    (repository / "src/a.txt").write_text("inside")
    result = client.get(f"/api/runs/{run['id']}/review")
    assert result.status_code == 200, result.text
    assert result.json()["files"] == ["src/a.txt"]
