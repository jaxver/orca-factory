from pathlib import Path

from orca_factory import implement, tick


def test_plans_against_a_fresh_detached_origin_main_and_removes_it(monkeypatch):
    calls = []
    monkeypatch.setattr(implement, "subprocess_git", lambda args, cwd: calls.append(list(args)) or "")
    with tick.planning_checkout(Path("/lane")) as root:
        assert root != Path("/lane") and root.name.startswith("factory-plan-")
    assert calls[0] == ["fetch", "origin", "main"]
    assert calls[1][:3] == ["worktree", "add", "--detach"] and calls[1][-1] == "origin/main"
    assert calls[1][3].startswith(str(implement.WORKTREE_ROOT))
    assert calls[-1][:3] == ["worktree", "remove", "--force"]


def test_falls_back_to_the_lane_checkout_when_the_fetch_fails(monkeypatch, capsys):
    def boom(args, cwd):
        raise RuntimeError("offline")

    monkeypatch.setattr(implement, "subprocess_git", boom)
    with tick.planning_checkout(Path("/lane")) as root:
        assert root == Path("/lane")
    assert "planning checkout unavailable" in capsys.readouterr().err


def test_digest_shows_the_review_verdict_of_a_posted_plan():
    report = tick.CycleReport(plans=[(5, "Thing [review: fixed]")])
    assert "#5 Thing [review: fixed]" in tick.format_digest(report)[1]


def test_anthropic_models_get_the_oauth_extension_others_do_not(monkeypatch, tmp_path):
    ext = tmp_path / "index.ts"
    ext.write_text("")
    monkeypatch.setenv("FACTORY_ANTHROPIC_EXTENSION", str(ext))
    assert tick.provider_extensions("anthropic/claude-sonnet-5-5") == [str(ext)]
    assert tick.provider_extensions("local/local") == []
    assert tick.provider_extensions("openai-codex/gpt-6.1-sol") == []


def test_runner_command_carries_the_extension_for_anthropic_only(monkeypatch, tmp_path):
    ext = tmp_path / "index.ts"
    ext.write_text("")
    monkeypatch.setenv("FACTORY_ANTHROPIC_EXTENSION", str(ext))
    seen = []

    class Done:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    tick.pi_runner("anthropic/claude-sonnet-5-5", thinking="high")("p", None, False)
    tick.pi_runner("local/local")("p", None, False)
    assert ["--extension", str(ext)] == seen[0][seen[0].index("--extension") : seen[0].index("--extension") + 2]
    assert "--extension" not in seen[1]


def test_missing_extension_warns_instead_of_silently_failing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("FACTORY_ANTHROPIC_EXTENSION", str(tmp_path / "nope.ts"))
    assert tick.provider_extensions("anthropic/x") == []
    assert "auth extension not found" in capsys.readouterr().err


def test_unset_anthropic_extension_returns_empty(monkeypatch):
    monkeypatch.delenv("FACTORY_ANTHROPIC_EXTENSION", raising=False)
    assert tick.provider_extensions("anthropic/claude-sonnet-5-6") == []


def test_pi_runner_requires_configured_existing_factory_run_pi(monkeypatch, tmp_path):
    import pytest

    monkeypatch.delenv("FACTORY_RUN_PI", raising=False)
    with pytest.raises(FileNotFoundError, match="FACTORY_RUN_PI is not configured"):
        tick.pi_runner("local/m")("p", None, False)

    missing = tmp_path / "missing_run_pi.py"
    monkeypatch.setenv("FACTORY_RUN_PI", str(missing))
    with pytest.raises(FileNotFoundError, match="missing file"):
        tick.pi_runner("local/m")("p", None, False)

def test_spec_stage_uses_writer_and_locked_reviewer(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from factory_fakes import FakeGitHub

    from orca_factory import github, spec

    commands = []

    class Done:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda cmd, **kw: commands.append(cmd) or Done())
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)

    def run_spec(gh, issue, writer, reviewer, git, root):
        writer("write", tmp_path, True)
        reviewer("review", tmp_path, False)

    monkeypatch.setattr(spec, "run_spec_item", run_spec)
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: k["spec_fn"](object()) or tick.CycleReport())
    assert tick.main(["--model", "local/m", "--review-model", "local/r", "--lock", str(tmp_path / "lock")]) == 0
    writer, reviewer = [cmd for cmd in commands if "--prompt" in cmd and cmd[cmd.index("--prompt") + 1] in ("write", "review")]
    assert "--write" in writer and "--tools" not in writer
    assert not any(part.endswith("agent_cli_bash.mjs") for part in writer)
    assert "--trusted-context" not in writer
    assert "--trusted-context" not in reviewer
    assert reviewer[reviewer.index("--tools") + 1] == tick.EXEC_TOOLS


def test_planning_sessions_get_trusted_context_and_restricted_bash_while_the_checker_stays_locked(monkeypatch):
    from orca_factory._agent_runner import EXEC_TOOLS

    seen = []

    class Done:
        returncode, stdout, stderr = 0, "ok", ""

    monkeypatch.setattr(tick.subprocess, "run", lambda cmd, **kw: seen.append(cmd) or Done())
    monkeypatch.setenv("FACTORY_AGENT_EXTENSION", "/opt/ext/custom_bash.mjs")
    tick.planning_runner("local/local")("plan", None, False)
    tick.checker_runner("local/local")("check", None, False)
    planning, checker = seen
    assert "--trusted-context" in planning
    assert planning[planning.index("--tools") + 1] == EXEC_TOOLS
    assert any(part.endswith("custom_bash.mjs") for part in planning)
    assert "--trusted-context" not in checker
    assert not any(part.endswith("custom_bash.mjs") for part in checker)
