"""`python -m orca_factory.converge`, the lane-exit counts and optional checker lane tool."""

from __future__ import annotations

import os

from factory_fakes import FakeGitHub
from test_factory_implement import MET, UNMET, _RemoteGit

from orca_factory import converge, github, implement, oracles, tick
from orca_factory._agent_runner import EXEC_TOOLS
from orca_factory.github import PullRequest


def _setup(monkeypatch, checker_answer, git=None, pr=True):
    gh = FakeGitHub()
    gh.seed(4, "Build it", ["plan:approved"])
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nChange foo.py")
    if pr:
        gh.prs["factory/issue-4"] = PullRequest(77, "factory/issue-4", checks_failing=False)
        gh.pr_texts[77] = ("Title", "Closes #4\n\n## What\n- agent text\n")
    seen = {}
    monkeypatch.setattr(github, "build_github", lambda: gh)
    monkeypatch.setattr(implement, "subprocess_git", git or _RemoteGit())
    monkeypatch.setattr(
        converge,
        "checker_runner",
        lambda model, thinking=None: seen.update(model=model, thinking=thinking) or (lambda p, c, w: checker_answer),
    )
    return gh, seen


def test_converge_prints_the_table_and_leaves_the_pr_alone_without_write(monkeypatch, capsys):
    gh, seen = _setup(monkeypatch, MET)
    assert converge.main(["4", "--model", "m/x", "--thinking", "low"]) == 0
    out = capsys.readouterr()
    assert "| a | met | t.py::t |" in out.out and "[converge] #4 PR #77 met 1/1" in out.err
    assert seen == {"model": "m/x", "thinking": "low"} and not hasattr(gh, "rewritten")


def test_converge_write_refreshes_only_the_convergence_section(monkeypatch):
    gh, _ = _setup(monkeypatch, MET)
    assert converge.main(["4", "--write"]) == 0
    number, title, body = gh.rewritten[0]
    assert (number, title) == (77, "Title") and body.startswith("Closes #4") and "- agent text" in body
    assert "## Plan convergence\n\n| Plan item" in body


def test_converge_exits_1_when_items_are_not_met_and_does_no_fix_pass(monkeypatch, capsys):
    git = _RemoteGit()
    gh, _ = _setup(monkeypatch, UNMET, git=git)
    assert converge.main(["4", "--write"]) == 1
    assert "met 0/1 (1 unmet)" in capsys.readouterr().err
    assert "UNRESOLVED" in gh.rewritten[0][2]
    assert not any(c[0] in ("push", "commit") for c in git.calls)


def test_converge_unusable_result_is_not_written(monkeypatch, capsys):
    gh, _ = _setup(monkeypatch, "garbage")
    assert converge.main(["4", "--write"]) == 1
    assert "not assessed" in capsys.readouterr().err and not hasattr(gh, "rewritten")


def test_converge_without_a_pr_or_a_plan_has_nothing_to_check(monkeypatch, capsys):
    _setup(monkeypatch, MET, pr=False)
    assert converge.main(["4"]) == 2 and "no open PR on factory/issue-4" in capsys.readouterr().err
    gh, _ = _setup(monkeypatch, MET)
    gh.comments.clear()
    assert converge.main(["4"]) == 2 and "no posted plan comment" in capsys.readouterr().err


def test_a_missing_token_aborts_before_any_check(monkeypatch, capsys):
    def no_token():
        raise github.MissingTokenError("no token")

    monkeypatch.setattr(github, "build_github", no_token)
    assert converge.main(["4"]) == 2 and "no token" in capsys.readouterr().err


def test_lane_exit_line_shows_counts_with_unverified_apart_from_unmet(capsys):
    gh = FakeGitHub()
    gh.seed(4, "t", ["plan:approved", "plan:proposed"])
    conv = implement.Convergence(
        tuple({"item": str(i), "status": s} for i, s in enumerate(["met"] * 26 + ["unverified"]))
    )
    tick.run_cycle(gh, None, lambda issue: (99, conv), tries=1)
    assert "[lane-exit] #4 held: PR #99 held: met 26/27 (1 unverified); unmet: 26" in capsys.readouterr().err
    assert "hold" in gh.labels(99)


def test_unassessed_lane_exit_says_so(capsys):
    gh = FakeGitHub()
    gh.seed(4, "t", ["plan:approved", "plan:proposed"])
    tick.run_cycle(gh, None, lambda issue: (99, implement.Convergence()), tries=1)
    assert "[lane-exit] #4 held: PR #99 held: not assessed" in capsys.readouterr().err
    assert "hold" in gh.labels(99)


def test_only_the_checker_gets_the_win_lane_tool_when_configured(monkeypatch, tmp_path):
    commands, envs = [], []

    class Result:
        returncode, stdout, stderr = 0, "ok", ""

    def fake_run(argv, **kwargs):
        commands.append(argv)
        envs.append(kwargs["env"])
        return Result()

    fake_run_pi = tmp_path / "run_pi.py"
    fake_run_pi.write_text("# stub\n", encoding="utf-8")
    monkeypatch.setattr(tick.subprocess, "run", fake_run)
    monkeypatch.setattr(os, "environ", {"PATH": "/bin", "GH_TOKEN": "sekrit", "FACTORY_RUN_PI": str(fake_run_pi)})
    monkeypatch.setattr(tick, "CHECK_LANE_HOSTS", "")
    tick.checker_runner("m", thinking="high")("p", None, False)
    command, env = commands[-1], envs[-1]
    assert command[command.index("--tools") + 1] == EXEC_TOOLS
    assert "PI_WIN_LANE_ALLOWED_HOSTS" not in env and "GH_TOKEN" not in env

    monkeypatch.setattr(tick, "CHECK_LANE_HOSTS", "check-host-1")
    tick.checker_runner("m", thinking="high")("p", None, False)
    command, env = commands[-1], envs[-1]
    assert command[command.index("--tools") + 1] == f"{EXEC_TOOLS},win_lane"
    assert env["PI_WIN_LANE_ALLOWED_HOSTS"] == "check-host-1" and "GH_TOKEN" not in env
    assert command[command.index("--timeout-seconds") + 1] == str(tick.CHECK_TIMEOUT_S)

    tick.pi_runner("m", tools=EXEC_TOOLS)("p", None, False)
    assert "win_lane" not in " ".join(commands[-1]) and "PI_WIN_LANE_ALLOWED_HOSTS" not in envs[-1]


def test_converge_resolves_alias_and_uses_model_default_effort(monkeypatch):
    _setup(monkeypatch, MET)
    seen = {}
    monkeypatch.setattr(
        converge,
        "checker_runner",
        lambda model, thinking=None: seen.update(model=model, thinking=thinking) or (lambda p, c, w: MET),
    )
    monkeypatch.delenv("FACTORY_REVIEW_THINKING", raising=False)
    monkeypatch.setenv("FACTORY_MODEL_ALIASES", '{"helium": "agy/gemini-helium"}')
    monkeypatch.setenv("FACTORY_MODEL_EFFORTS", '{"agy/gemini-helium": "high"}')
    assert converge.main(["4", "--model", "helium"]) == 0
    assert seen == {"model": "agy/gemini-helium", "thinking": "high"}


def test_converge_exits_1_when_oracle_fails_even_if_plan_met(monkeypatch, capsys):
    gh, _ = _setup(monkeypatch, MET)
    gh.pr_texts[77] = (
        "Title",
        "Closes #4\n\n<!-- verification-record:start -->\nverified_sha: deadbeef\n<!-- verification-record:end -->\n",
    )

    class _ShaGit(_RemoteGit):
        def __call__(self, args, cwd):
            if args[:1] == ["rev-parse"] and args[1] == "origin/factory/issue-4":
                return "1234567890abcdef1234567890abcdef12345678\n"
            return super().__call__(args, cwd)

    monkeypatch.setattr(implement, "subprocess_git", _ShaGit())
    assert converge.main(["4", "--write"]) == 1
    err = capsys.readouterr().err
    assert "[oracles]" in err and "verification-record" in err and "deadbeef" in err
    assert gh.rewritten[0][0] == 77 and "## Plan convergence" in gh.rewritten[0][2]


def test_converge_checks_files_at_fetched_head(monkeypatch, tmp_path, capsys):
    gh, _ = _setup(monkeypatch, MET)
    gh.pr_texts[77] = ("Title", "<!-- verification-record:start -->\n`evidence.py`\n<!-- verification-record:end -->")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "evidence.py").write_text("present", encoding="utf-8")
    head = tmp_path / "head"
    head.mkdir()
    monkeypatch.setattr(github, "REPO_ROOT", checkout)
    original_mk = converge._shared.mk_worktree
    original_rm = converge._shared.rm_worktree
    oracle_worktrees = []

    def mk(git, root, managed, prefix, branch, base=None, *, detach=False):
        if prefix == "oracle-":
            oracle_worktrees.append((base, detach))
            return head
        return original_mk(git, root, managed, prefix, branch, base, detach=detach)

    def rm(git, root, worktree, *, managed_root=None):
        if worktree != head:
            original_rm(git, root, worktree, managed_root=managed_root)

    class HeadGit(_RemoteGit):
        def __call__(self, args, cwd):
            if args == ["rev-parse", "origin/factory/issue-4"]:
                return "a" * 40
            return super().__call__(args, cwd)

    monkeypatch.setattr(implement, "subprocess_git", HeadGit())
    monkeypatch.setattr(converge._shared, "mk_worktree", mk)
    monkeypatch.setattr(converge._shared, "rm_worktree", rm)
    assert converge.main(["4"]) == 1
    assert oracle_worktrees == [("a" * 40, True)]
    assert "evidence.py" in capsys.readouterr().err


def test_converge_skip_oracles_bypasses_oracle_failure(monkeypatch, capsys):
    gh, _ = _setup(monkeypatch, MET)
    gh.pr_texts[77] = (
        "Title",
        "Closes #4\n\n<!-- verification-record:start -->\nverified_sha: deadbeef\n<!-- verification-record:end -->\n",
    )
    called = []
    monkeypatch.setattr(oracles, "run_executable_oracles", lambda *a, **k: called.append(1) or [])
    assert converge.main(["4", "--skip-oracles"]) == 0
    assert not called
    assert "[oracles]" not in capsys.readouterr().err


def test_converge_warn_only_oracle_does_not_fail(monkeypatch, capsys):
    _setup(monkeypatch, MET)
    monkeypatch.setattr(
        oracles,
        "run_executable_oracles",
        lambda *a, **k: [oracles.OracleFinding("verification-record", "warn", "t", "heads up")],
    )
    assert converge.main(["4"]) == 0
    err = capsys.readouterr().err
    assert "[WARN] verification-record (t): heads up" in err
