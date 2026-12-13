"""Git inspection errors retain bounded diagnostics without known secrets."""

import subprocess

import pytest

from agents_ide.domain.workspace import _git
from agents_ide.errors import AppError


def test_git_failure_retains_redacted_diagnostics(tmp_path, monkeypatch):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0], 128, "", "fatal: permission denied token=private-value\n" + "x" * 9000
        ),
    )
    with pytest.raises(AppError) as caught:
        _git(tmp_path, ["status", "--porcelain"])
    error = caught.value
    assert error.code == "git_unavailable"
    assert error.details["command"] == ["status", "--porcelain"]
    assert error.details["path"] == str(tmp_path)
    assert error.details["exit_code"] == 128
    assert error.details["stderr"].startswith("fatal: permission denied token=[REDACTED]")
    assert len(error.details["stderr"]) == 8192
    assert "private-value" not in error.details["stderr"]


@pytest.mark.parametrize(
    "error", [PermissionError(13, "denied"), subprocess.TimeoutExpired("git", 30)]
)
def test_git_launch_failure_identifies_cause(tmp_path, monkeypatch, error):
    def failed(*args, **kwargs):
        assert kwargs["timeout"] == 30
        raise error

    monkeypatch.setattr(subprocess, "run", failed)
    with pytest.raises(AppError) as caught:
        _git(tmp_path, ["rev-parse", "--show-toplevel"])
    assert caught.value.code == "git_unavailable"
    assert caught.value.details["error_type"] == type(error).__name__
    assert caught.value.details["errno"] == getattr(error, "errno", None)
