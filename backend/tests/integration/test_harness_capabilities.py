import json
import sys
from pathlib import Path

import pytest

from agents_ide.services import harness_capabilities as checks
from agents_ide.worker.processes import ProcessGroup


def _profile(authenticated, path, kind="opencode"):
    client, headers = authenticated
    response = client.post(
        "/api/harness_profiles",
        headers=headers,
        json={"name": "Diagnostic", "harness_kind": kind, "executable_path": str(path)},
    )
    assert response.status_code == 201, response.text
    resource = f"/api/harness_profiles/{response.json()['id']}"
    return resource, resource + "/capabilities"


def _intercept_acp(monkeypatch, code):
    processes = []
    start = ProcessGroup.popen_stdio

    def redirect(group, argv, cwd, env, **kwargs):
        assert argv[1:] == ["acp"]
        proc = start(group, [sys.executable, "-c", code], cwd, env, **kwargs)
        processes.append(proc)
        return proc

    monkeypatch.setattr(ProcessGroup, "popen_stdio", redirect)
    return processes


def test_initialize_observations_and_stale_installation(authenticated, monkeypatch, tmp_path):
    resource, url = _profile(authenticated, Path(sys.executable))
    client, headers = authenticated
    assert client.get(url).json()["status"] == "untested"
    trace = tmp_path / "request.json"
    response = {
        "jsonrpc": "2.0",
        "id": 1,
        "result": {
            "protocolVersion": 1,
            "agentInfo": {"version": "2.5.1"},
            "authMethods": [{"id": "browser", "description": "private description"}],
            "agentCapabilities": {"loadSession": True, "promptCapabilities": {"image": True}},
        },
    }
    procs = _intercept_acp(
        monkeypatch,
        f"""
import sys, pathlib
pathlib.Path({str(trace)!r}).write_text(sys.stdin.readline())
print({json.dumps(response)!r}, flush=True)
sys.stdin.read()
""",
    )
    result = client.post(url, headers=headers)
    assert result.status_code == 200, result.text
    report = result.json()
    assert (report["status"], report["version"], report["auth_methods"]) == (
        "ok",
        "2.5.1",
        ["browser"],
    )
    assert report["capabilities"] == {
        "initialize": "verified",
        "resume_session": "advertised",
        "image_prompts": "advertised",
        "write_isolation": "unverified",
        "permission_requests": "unverified",
    }
    assert report["tested_at"] and "private description" not in result.text
    request = json.loads(trace.read_text())
    assert request["method"] == "initialize"
    assert request["params"] == {"protocolVersion": 1, "clientCapabilities": {}}
    assert procs[0].poll() is not None
    assert client.get(url).json() == report
    version = client.get(resource).json()["version"]
    changed = client.patch(
        resource,
        headers=headers,
        json={
            "executable_path": str(tmp_path / "replacement.exe"),
            "expected_version": version,
        },
    )
    assert changed.status_code == 200, changed.text
    stale = client.get(url).json()
    assert stale["status"] == "stale" and stale["version"] is None
    assert set(stale["capabilities"].values()) == {"unverified"}


@pytest.mark.parametrize("reply", ["import time; time.sleep(20)", "print('not json')"])
def test_broken_handshake_returns_failed_and_cleans_up(authenticated, monkeypatch, reply):
    _, url = _profile(authenticated, Path(sys.executable))
    client, headers = authenticated
    monkeypatch.setattr(checks, "PROBE_TIMEOUT", 0.6)
    procs = _intercept_acp(monkeypatch, reply)
    result = client.post(url, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "failed"
    assert set(result.json()["capabilities"].values()) == {"unverified"}
    assert procs[0].poll() is not None


def test_codex_probe_reports_only_observed_features(authenticated, monkeypatch):
    client, headers = authenticated
    _, url = _profile(authenticated, Path(sys.executable), kind="codex")
    closed = []

    class Runtime:
        server_version = "codex-cli 0.153.4"

        def close(self):
            closed.append(True)

    monkeypatch.setattr(checks.CodexRuntime, "start", lambda **kwargs: Runtime())
    result = client.post(url, headers=headers)
    assert result.status_code == 200, result.text
    assert result.json()["capabilities"] == {
        "initialize": "verified",
        "model_catalog": "verified",
        "resume_session": "unverified",
        "permission_requests": "unverified",
        "write_isolation": "unverified",
    }
    assert closed == [True]


def test_installation_changed_during_probe_does_not_publish_success(
    authenticated, tmp_path, monkeypatch
):
    executable = tmp_path / "opencode.exe"
    executable.write_bytes(b"fixture")
    executable.chmod(0o755)
    _, url = _profile(authenticated, executable)
    client, headers = authenticated

    def replace_installation(kind, path, report):
        executable.write_bytes(b"new version installed during probe")
        report.capabilities["initialize"] = "verified"

    monkeypatch.setattr(checks, "_observe", replace_installation)
    assert client.post(url, headers=headers).status_code == 409
    assert client.get(url).json()["status"] == "untested"
