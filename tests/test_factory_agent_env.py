"""Agent sessions must never inherit the factory bot token through the environment."""

import os

from orca_factory import github, implement, tick


def test_pi_runner_strips_factory_credentials_from_the_child_env(monkeypatch, tmp_path):
    captured = {}

    class Result:
        returncode, stdout, stderr = 0, "ok", ""

    def fake_run(command, capture_output, text, check, env, timeout=None):
        captured["env"] = env
        return Result()

    fake_run_pi = tmp_path / "run_pi.py"
    fake_run_pi.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(tick.subprocess, "run", fake_run)
    monkeypatch.setattr(
        os,
        "environ",
        {"PATH": "/bin", "HOME": "/h", "FACTORY_GH_TOKEN": "sekrit", "GH_TOKEN": "gh", "FACTORY_RUN_PI": str(fake_run_pi)},
    )
    tick.pi_runner("local/model")("prompt", None, False)
    env = captured["env"]
    assert "FACTORY_GH_TOKEN" not in env and "GH_TOKEN" not in env
    assert env["PATH"] == "/bin"


def test_git_children_get_a_sanitized_base_env():
    base = github.sanitized_env({"PATH": "/bin", "FACTORY_GH_TOKEN": "sekrit", "GH_TOKEN": "gh", "HOME": "/h"})
    env = implement.git_env("sekrit", base)
    assert "FACTORY_GH_TOKEN" not in env and "GH_TOKEN" not in env
    assert env["PATH"] == "/bin"
    assert "sekrit" not in "".join(v for k, v in env.items() if k.startswith("GIT_CONFIG_KEY"))


def test_pi_runner_fails_loudly_when_the_session_returns_no_text(monkeypatch):
    """An exit-0 run with an empty final must not read as a finished no-op build (issue #1107 pattern)."""
    import pytest

    class Result:
        returncode, stdout, stderr = 0, "", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(RuntimeError, match="no final text"):
        tick.pi_runner("local/model")("prompt", None, False)


def test_pi_runner_reports_a_provider_outage_when_the_empty_final_is_provider_shaped(monkeypatch):
    import pytest

    class Result:
        returncode = 0
        stdout = "Pi provider rejected the request without consuming tokens; not retrying.\n"
        stderr = ""

    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(tick.ProviderUnavailable):
        tick.pi_runner("local/model")("prompt", None, False)
