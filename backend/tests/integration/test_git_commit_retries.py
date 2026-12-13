"""Commit generation failures retry safely; Git writes never replay blindly."""

import asyncio
import json
import time
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from test_stage4_review import make_run
from test_stage5_review import run_now
from test_stage7_review import chain
from test_stage8_git_plan import command
from test_stage8_git_plan import repository as repository_fixture

from agents_ide.adapters.base import (
    AdapterError,
    AgentAdapter,
    AgentResult,
    ExternalOutcome,
    LLMResult,
)
from agents_ide.adapters.fake import FakeLLMAdapter, FakeScenario
from agents_ide.adapters.llm_http import HttpLLMAdapter
from agents_ide.domain.commit_messages import DEFAULT_MESSAGE_TIMEOUT_SECONDS
from agents_ide.engine.runner import Runner
from agents_ide.persistence.models import ArtifactManifest, Run, StepAttempt, StepExecution

repository = repository_fixture


def commit_run(authenticated, repository, monkeypatch, *, retries=None, config=None):
    class EditingAgent(AgentAdapter):
        name = "editing-agent"

        def run(self, request):
            (Path(request.workspace_path) / "src/a.txt").write_text("changed\n")
            return AgentResult(ExternalOutcome.SUCCEEDED, "done", {"text": "done"}, None)

    commit = {
        "id": "commit",
        "type": "GitCommit",
        "config": {
            "allowlist": ["src/**"],
            "generate_message": True,
            "message_generation": {"connection_id": "CONNECTION", "model": "message-model"},
            **(config or {}),
        },
    }
    if retries is not None:
        commit["max_retries"] = retries
    graph = chain(
        {
            "id": "agent",
            "type": "AgentTask",
            "config": {"prompt": "edit", "harness_profile_id": "PROFILE", "model": "test"},
        },
        commit,
    )
    run, factory = make_run(authenticated, repository.parent, graph=graph, execution_mode="real")
    monkeypatch.setattr(
        Runner, "_build_adapters", lambda *_: (EditingAgent(), FakeLLMAdapter(FakeScenario()))
    )
    return run, factory


def attempts(factory):
    with factory() as session:
        return session.scalars(
            select(StepAttempt)
            .join(StepExecution, StepAttempt.execution_id == StepExecution.id)
            .where(StepExecution.node_id == "commit")
            .order_by(StepAttempt.attempt_index)
        ).all()


@pytest.mark.parametrize(
    "code,outcome",
    [
        ("provider_transport_error", ExternalOutcome.UNKNOWN),
        ("provider_response_unknown", ExternalOutcome.UNKNOWN),
        ("provider_read_timeout", ExternalOutcome.UNKNOWN),
        ("provider_unavailable", ExternalOutcome.UNKNOWN),
        ("provider_rate_limited", ExternalOutcome.RETRYABLE_FAILURE),
        ("provider_connect_timeout", ExternalOutcome.RETRYABLE_FAILURE),
    ],
)
def test_transient_generation_failures_retry_before_one_commit(
    authenticated, repository, settings, monkeypatch, code, outcome
):
    requests = []

    def generate(self, request):
        requests.append(request)
        assert 0 < request.deadline_at - time.time() <= DEFAULT_MESSAGE_TIMEOUT_SECONDS
        if len(requests) <= 2:
            # A lost response is unknown to the provider adapter, but it is
            # safe for this text-only generation to retry before any Git write.
            return LLMResult(
                outcome,
                "",
                None,
                None,
                error=AdapterError(
                    code, "Temporary error", "unknown", {"retry_after_seconds": 0.8}
                ),
            )
        return LLMResult(ExternalOutcome.SUCCEEDED, "fix: update file", None, None)

    monkeypatch.setattr(HttpLLMAdapter, "run", generate)
    run, factory = commit_run(authenticated, repository, monkeypatch)
    result = run_now(run, factory, settings)
    assert result.final_state == "completed", result
    assert [a.status for a in attempts(factory)] == ["failed", "failed", "succeeded"]
    saved_attempts = attempts(factory)
    assert saved_attempts[1].started_at - saved_attempts[0].finished_at >= 0.7
    assert command(repository, "rev-list", "--count", "HEAD") == "2"
    assert command(repository, "status", "--porcelain") == ""
    with factory() as session:
        intents = session.scalars(
            select(ArtifactManifest).where(ArtifactManifest.schema_type == "git_intent")
        ).all()
        assert len(intents) == 1


@pytest.mark.parametrize(
    "code,outcome,retries,expected_calls",
    [
        ("provider_transport_error", ExternalOutcome.UNKNOWN, 0, 1),
        ("provider_transport_error", ExternalOutcome.UNKNOWN, 1, 2),
        ("provider_unauthorized", ExternalOutcome.PERMISSION_DENIED, 2, 1),
        ("provider_quota_exhausted", ExternalOutcome.UNAVAILABLE, 2, 1),
        ("configuration_invalid", ExternalOutcome.CONFIRMED_FAILURE, 2, 1),
    ],
)
def test_retry_limit_and_permanent_errors_leave_no_commit(
    authenticated, repository, settings, monkeypatch, code, outcome, retries, expected_calls
):
    monkeypatch.setattr(
        HttpLLMAdapter,
        "run",
        lambda *_: LLMResult(
            outcome, "", None, None, error=AdapterError(code, "Failure", "unknown")
        ),
    )
    run, factory = commit_run(authenticated, repository, monkeypatch, retries=retries)
    assert run_now(run, factory, settings).final_state == "waiting_input"
    assert len(attempts(factory)) == expected_calls
    assert command(repository, "rev-list", "--count", "HEAD") == "1"
    assert command(repository, "diff", "--cached", "--name-only") == ""
    with factory() as session:
        reason = json.loads(session.get(Run, run["id"]).waiting_reason_json)
        assert reason["code"] == "configuration_invalid"
        if code == "provider_transport_error":
            assert reason["details"]["reason"] == "retry_limit_exceeded"
            assert reason["details"]["last_error"]["reason"] == code


def test_hung_http_generation_is_cancelled_then_retried(
    authenticated, repository, settings, monkeypatch
):
    calls = []
    cancelled = []

    async def respond(request):
        calls.append(request)
        if len(calls) == 1:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                cancelled.append(True)
                raise
        return httpx.Response(200, json={"choices": [{"message": {"content": "fix: file"}}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(**kw, transport=httpx.MockTransport(respond))
    )
    run, factory = commit_run(
        authenticated, repository, monkeypatch, config={"message_timeout_seconds": 1}
    )
    started = time.monotonic()
    result = run_now(run, factory, settings)
    assert result.final_state == "completed", result
    assert time.monotonic() - started < 30
    assert len(calls) == 2 and cancelled == [True]
    assert len(attempts(factory)) == 2
    assert command(repository, "rev-list", "--count", "HEAD") == "2"


@pytest.mark.parametrize("hook,commits", [("pre-commit", "1"), ("post-commit", "2")])
def test_hung_git_hook_times_out_without_replaying_commit(
    authenticated, repository, settings, monkeypatch, hook, commits
):
    script = repository / ".git/hooks" / hook
    script.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
    script.chmod(0o755)
    run, factory = commit_run(
        authenticated,
        repository,
        monkeypatch,
        config={"generate_message": False, "message": "fix: file", "git_timeout_seconds": 1},
    )
    started = time.monotonic()
    result = run_now(run, factory, settings)
    assert result.final_state == "waiting_input", result
    assert time.monotonic() - started < 30
    assert len(attempts(factory)) == 1
    assert attempts(factory)[0].error_code == "git_timeout"
    assert command(repository, "rev-list", "--count", "HEAD") == commits
