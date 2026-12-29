from pathlib import Path

import pytest
from factory_fakes import FakeGitHub

from orca_factory import implement, labels
from orca_factory._verification_record import MAX_BRIEFING_LINES, briefing_line_count
from orca_factory.github import PullRequest

HEAD = "c" * 40


class FakeGit:
    def __init__(
        self,
        commits="1",
        dirty="",
        worktrees="",
        commit_failures=0,
        hook_fixes=False,
        remove_failures=0,
        unsaved="0",
        branch_exists=False,
        rebase_conflict=False,
    ):
        self.calls, self.commits, self.dirty = [], commits, dirty
        self.worktrees = worktrees
        self.commit_failures = commit_failures
        self.hook_fixes = hook_fixes
        self.remove_failures = remove_failures
        self.unsaved = unsaved
        self.branch_exists = branch_exists
        self.rebase_conflict = rebase_conflict

    def __call__(self, args, cwd):
        self.calls.append(list(args))
        if args[:2] == ["rev-list", "--count"]:
            return self.commits if args[2] == "origin/main..HEAD" else self.unsaved
        if args[:2] == ["rev-parse", "--verify"]:
            if not self.branch_exists:
                raise RuntimeError("git rev-parse --verify failed: fatal: Needed a single revision")
            return "a"
        if args[:2] == ["status", "--porcelain"]:
            if self.hook_fixes and any(c[:2] == ["commit", "-m"] for c in self.calls):
                self.hook_fixes = False
                self.dirty = " M fixed.py\n"
            return self.dirty
        if args == ["rev-parse", "HEAD"]:
            return HEAD
        if args[:3] == ["worktree", "list", "--porcelain"]:
            return self.worktrees
        if args[:2] == ["worktree", "remove"] and self.remove_failures:
            self.remove_failures -= 1
            raise RuntimeError("git worktree remove failed: not a working tree")
        if args[:1] == ["rebase"] and args[1:2] != ["--abort"] and self.rebase_conflict:
            raise RuntimeError("git rebase failed: CONFLICT (content): Merge conflict in app/x.py")
        if args[:2] == ["commit", "-m"] and self.commit_failures:
            self.commit_failures -= 1
            raise RuntimeError("git commit failed: files were modified by this hook")
        return ""


def _gh():
    gh = FakeGitHub()
    gh.seed(4, "Build it", [labels.PROPOSED, labels.APPROVED])
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nChange foo.py")
    return gh


def test_opens_real_pr_from_factory_branch_with_plan_in_body():
    gh, git, seen = _gh(), FakeGit(), {}

    def runner(prompt, cwd, write, **kw):
        seen.update(prompt=prompt, write=write)
        return "done"

    pr, converged = implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert pr == 501 and not converged
    branch, title, body = gh.opened[0]
    assert branch == "factory/issue-4" and "#4" in title and "Change foo.py" in body and "Closes #4" in body
    assert seen["write"] is True and "Change foo.py" in seen["prompt"]
    assert ["push", "origin", "factory/issue-4"] in git.calls
    assert not any("--force-with-lease" in call for call in git.calls)
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert adds and str(adds[0][5]).startswith(str(implement.WORKTREE_ROOT))


def test_push_gate_runs_on_the_branch_before_every_push(factory_push_gate_calls):
    gh, git = _gh(), FakeGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert [base for _, base in factory_push_gate_calls] == ["origin/main"]


def test_a_failing_push_gate_stops_the_push(monkeypatch):
    def refuse(worktree, base):
        raise RuntimeError("push gate failed; not pushing:\nb.py:1:8: F401 unused import")

    monkeypatch.setattr(implement, "run_push_gate", refuse)
    gh, git = _gh(), FakeGit()
    with pytest.raises(RuntimeError, match="F401"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert not any(call[:1] == ["push"] for call in git.calls)
    assert gh.opened == []


def test_first_push_of_a_new_branch_skips_the_rebase():
    """Origin does not have the branch on the first cycle; the fetch must not abort the push."""

    class NewBranchGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return ""
            return super().__call__(args, cwd)

    gh, git = _gh(), NewBranchGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert ["push", "origin", "factory/issue-4"] in git.calls
    assert not any(call[0] == "rebase" for call in git.calls)


def test_existing_remote_branch_is_rebased_not_overwritten():
    """An interleaved commit on the branch is integrated (fast-forward push), not dropped."""

    class RemoteBranchGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return f"refs/heads/{args[3]}\n"
            return super().__call__(args, cwd)

    gh, git = _gh(), RemoteBranchGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert ["rebase", "origin/factory/issue-4"] in git.calls
    assert ["push", "origin", "factory/issue-4"] in git.calls


def test_existing_pr_is_reused_not_duplicated():
    gh = _gh()
    pr_number, _ = implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"))
    again, again_converged = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("agent re-run"), FakeGit(), Path("/repo")
    )
    assert again == pr_number and len(gh.opened) == 1


def test_no_commits_is_a_failure_not_an_empty_pr():
    gh = _gh()
    with pytest.raises(RuntimeError, match="no commits"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(commits="0"), Path("/repo"))
    assert gh.opened == []


def test_uncommitted_agent_work_is_committed():
    gh, git = _gh(), FakeGit(dirty=" M foo.py")
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert ["add", "-A"] in git.calls
    assert any(call[:1] == ["commit"] for call in git.calls)


def test_missing_plan_comment_refuses_to_implement():
    gh = FakeGitHub()
    gh.seed(4, "Build it", [labels.PROPOSED, labels.APPROVED])
    with pytest.raises(RuntimeError, match="plan"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"))


def test_implementer_takes_the_latest_plan_after_a_revision():
    gh = _gh()
    gh.comment(4, "Please also cover bar.py.")
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nChange foo.py and bar.py")
    seen = {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), FakeGit(), Path("/repo"))
    assert "Change foo.py and bar.py" in seen["p"] and "Change foo.py and bar.py" in gh.opened[0][2]


def test_worktree_gets_the_shared_backend_venv_so_push_hooks_can_run(tmp_path):
    repo = tmp_path / "repo"
    (repo / implement.VENV).mkdir(parents=True)
    worktree = tmp_path / "wt"
    (worktree / implement.VENV).parent.mkdir(parents=True)
    implement.link_venv(repo, worktree)
    link = worktree / implement.VENV
    assert link.is_symlink() and link.resolve() == (repo / implement.VENV).resolve()
    implement.link_venv(repo, worktree)


def test_missing_source_venv_is_ignored(tmp_path):
    worktree = tmp_path / "wt"
    (worktree / implement.VENV).parent.mkdir(parents=True)
    implement.link_venv(tmp_path / "none", worktree)
    target = worktree / implement.VENV
    assert not target.exists()
    assert not target.is_symlink()


def test_network_git_commands_authenticate_as_the_bot_not_the_box_credentials():
    env = implement.git_env("tok123", {"PATH": "/bin"})
    assert env["GIT_CONFIG_COUNT"] == "2"
    assert env["GIT_CONFIG_KEY_0"] == "credential.helper" and env["GIT_CONFIG_VALUE_0"] == ""
    assert env["GIT_CONFIG_KEY_1"] == "http.https://github.com/.extraheader"
    import base64

    encoded = base64.b64encode(b"x-access-token:tok123").decode()
    assert env["GIT_CONFIG_VALUE_1"] == f"AUTHORIZATION: basic {encoded}"
    assert env["PATH"] == "/bin" and "tok123" not in "".join(
        v for k, v in env.items() if k.startswith("GIT_CONFIG_KEY")
    )


def test_failure_output_never_contains_the_token():
    assert "tok123" not in implement.redact("fatal: bad tok123 header", "tok123")


def _checker(*answers):
    items = list(answers)
    calls = []

    def run(prompt, cwd, write):
        calls.append(write)
        return items.pop(0)

    run.calls = calls
    return run


MET = '{"criteria": [{"item": "a", "status": "met", "evidence": "t.py::t"}]}'
UNMET = '{"criteria": [{"item": "b|c", "status": "unmet", "evidence": "no test"}]}'


def test_prompt_tells_agent_to_follow_tasks_and_stop_on_contradiction():
    gh, seen = _gh(), {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), FakeGit(), Path("/repo"))
    assert "Tasks in order" in seen["p"] and "contradicts the plan" in seen["p"] and "STOP and ask" in seen["p"]


def test_prompt_forbids_the_agent_from_watching_ci_on_its_own_pr():
    """Close-out is the review/repair loop's job: an agent parking on an armed CI watcher sits idle,
    and the pane runner reads idle-without-marker as a stalled build and dismantles it (#869)."""
    gh, seen = _gh(), {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), FakeGit(), Path("/repo"))
    assert "CI close-out is not yours" in seen["p"] and "Do NOT arm CI watchers" in seen["p"]
    assert "FACTORY-BUILD-DONE" in seen["p"]


def test_spec_prompt_forbids_the_agent_from_watching_ci_on_its_own_pr():
    gh, seen = _gh(), {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), FakeGit(), Path("/repo"))
    spec_seen = {}
    implement.implement_item(
        _spec_gh(False),
        gh.issue(4),
        lambda p, c, w, **k: None,
        SpecGit(),
        Path("/repo"),
        spec_runner=lambda p, c, w, **k: spec_seen.setdefault("p", p) or "",
    )
    assert "CI close-out is not yours" in spec_seen["p"] and "Do NOT arm CI watchers" in spec_seen["p"]


def test_convergence_table_goes_into_the_pr_body_read_only_check():
    gh = _gh()
    checker = _checker(MET)
    pr, converged = implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), checker=checker)
    body = gh.opened[0][2]
    assert "## Plan convergence" in body and "| a | met | t.py::t |" in body
    assert checker.calls == [False] and bool(converged)


def test_unmet_items_trigger_one_fix_pass_then_recheck_after_the_fix_is_pushed():
    gh, git, runs, order = _gh(), FakeGit(dirty=" M f.py"), [], []
    checks = _checker(UNMET, MET)

    def checker(prompt, cwd, write):
        order.append(("check", sum(1 for c in git.calls if c[0] == "push")))
        return checks(prompt, cwd, write)

    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: runs.append(p) or "", git, Path("/repo"), checker=checker
    )
    assert len(runs) == 2 and "does not satisfy" in runs[1] and "b|c" in runs[1]
    assert "| a | met |" in gh.opened[0][2] and bool(converged)
    assert order == [("check", 1), ("check", 2)]
    assert any(c[:1] == ["commit"] and "close plan gaps" in c[-1] for c in git.calls)


def test_still_unmet_after_fix_fails_closed():
    """Residual unmet is not silently accepted as a completed plan."""
    gh = _gh()
    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), checker=_checker(UNMET, UNMET)
    )
    assert pr == 501 and not converged
    assert "UNRESOLVED" in gh.opened[0][2] and "unmet" in gh.opened[0][2] and "b\\|c" in gh.opened[0][2]


def test_failing_or_garbled_check_fails_closed_but_never_blocks_the_pr():
    gh = _gh()
    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), checker=_checker("garbage")
    )
    assert pr == 501 and not converged
    assert "UNRESOLVED" in gh.opened[0][2] and "did not return a usable result" in gh.opened[0][2]
    gh2 = _gh()

    def boom(*a):
        raise RuntimeError("down")

    pr2, converged2 = implement.implement_item(gh2, gh2.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), checker=boom)
    assert len(gh2.opened) == 1 and pr2 == 501 and not converged2


def test_plan_completing_a_branch_builds_from_that_branch():
    """A plan whose first line completes an existing branch builds on it, not origin/main (issue #1056)."""
    gh = _gh()
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nCompletes branch fix/hardening. Flip the default.")

    class ExistingGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return f"refs/heads/{args[3]}\n"
            return super().__call__(args, cwd)

    git = ExistingGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    adds = [c for c in git.calls if c[:4] == ["worktree", "add", "--force", "-B"]]
    assert adds and adds[0][6] == "origin/fix/hardening"
    assert "Completes origin/fix/hardening." in gh.opened[0][2]


def test_base_directive_with_origin_prefix_is_normalized():
    gh = _gh()
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nCompletes branch origin/fix/hardening. Flip.")

    class ExistingGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return f"refs/heads/{args[3]}\n"
            return super().__call__(args, cwd)

    git = ExistingGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert ["fetch", "origin", "+refs/heads/fix/hardening:refs/remotes/origin/fix/hardening"] in git.calls


def test_missing_base_branch_fails_before_the_agent_runs():
    gh = _gh()
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nCompletes branch fix/ghost. Flip.")
    with pytest.raises(RuntimeError, match="fix/ghost"):
        implement.implement_item(
            gh, gh.issue(4), lambda *a, **k: pytest.fail("agent ran on a missing base"), FakeGit(), Path("/repo")
        )
    assert gh.opened == []


def test_plans_without_a_base_directive_build_from_main():
    gh, git = _gh(), FakeGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    adds = [c for c in git.calls if c[:4] == ["worktree", "add", "--force", "-B"]]
    assert adds and adds[0][6] == "origin/main"
    assert "completes origin/" not in gh.opened[0][2]


def test_commit_subject_is_cut_to_the_conventional_commit_limit():
    """Long issue titles must not kill the build at the commit-msg hook (issue #1057)."""
    gh = FakeGitHub()
    gh.seed(
        4,
        "5.5 flaky-test-fixer: automatic workflow_run trigger path is inert but has mixed provenance",
        [labels.PROPOSED, labels.APPROVED],
    )
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nChange foo.py")
    git = FakeGit(dirty=" M f.py")
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    subject = next(c[c.index("-m") + 1] for c in git.calls if c[:1] == ["commit"])
    assert len(subject) <= 100 and subject.startswith("feat: implement #4")



class SpecGit(FakeGit):
    """Creating the worktree also lays down the spec files the branch would carry; origin has the spec branch."""

    def __call__(self, args, cwd):
        if args[:1] == ["ls-remote"]:
            return "refs/heads/factory/spec-4\n"
        if args[:2] == ["worktree", "add"]:
            spec_dir = Path(args[-2]) / "specs" / "120-thing"
            spec_dir.mkdir(parents=True)
            (spec_dir / "tasks.md").write_text("- [ ] T001 [P] do the thing\n", encoding="utf-8")
            (spec_dir / "spec.md").write_text("SPEC-BODY\n", encoding="utf-8")
        return super().__call__(args, cwd)


def _spec_gh(spec_pr_open):
    gh = FakeGitHub()
    gh.seed(4, "Build it", [labels.PROPOSED, labels.APPROVED])
    gh.comment(4, "**Plan** (kind: feature, size: s, spec: specs/120-thing)\n\nBuild specs/120-thing.")
    if spec_pr_open:
        gh.open_pr("factory/spec-4", "spec", "body")
    return gh


def test_spec_backed_plan_uses_the_spec_runner_and_the_spec_prompt():
    gh, git, local, strong = _spec_gh(False), SpecGit(), [], []
    implement.implement_item(
        gh,
        gh.issue(4),
        lambda p, c, w, **k: local.append(p) or "",
        git,
        Path("/repo"),
        spec_runner=lambda p, c, w, **k: strong.append(p) or "",
    )
    assert local == [] and len(strong) == 1
    prompt = strong[0]
    assert "specs/120-thing" in prompt and "tasks.md" in prompt
    assert "Haiku" in prompt and "[P]" in prompt and "main session" in prompt


def test_spec_backed_convergence_check_sees_the_tasks_and_spec_not_just_the_pointer():
    gh, checks = _spec_gh(False), []
    implement.implement_item(
        gh,
        gh.issue(4),
        lambda *a, **k: "",
        SpecGit(),
        Path("/repo"),
        checker=lambda p, c, w, **k: checks.append(p) or '{"criteria": []}',
        spec_runner=lambda *a, **k: "",
    )
    assert "T001" in checks[0] and "SPEC-BODY" in checks[0]


def test_branches_from_the_open_spec_branch_so_an_unmerged_spec_is_in_the_tree():
    gh, git = _spec_gh(True), SpecGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"), spec_runner=lambda *a, **k: "")
    add = next(call for call in git.calls if call[:2] == ["worktree", "add"])
    assert add[-1] == "origin/factory/spec-4"
    assert any(call[0] == "fetch" and "factory/spec-4" in call[-1] for call in git.calls)


def test_spec_branch_edits_during_the_build_refuse_the_pr():
    """A maintainer pushing to the spec PR mid-build must not yield an implementation PR that reverts the edits."""

    class MovingGit(SpecGit):
        def __init__(self):
            super().__init__()
            self.parsed = iter(["1111111", "2222222"])

        def __call__(self, args, cwd):
            if args[:1] == ["rev-parse"] and "--verify" not in args:
                return next(self.parsed)
            return super().__call__(args, cwd)

    gh = _spec_gh(True)
    seeded = list(gh.opened)
    with pytest.raises(RuntimeError, match="spec branch"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", MovingGit(), Path("/repo"), spec_runner=lambda *a, **k: "")
    assert gh.opened == seeded


def test_branches_from_main_once_the_spec_pr_is_gone():
    gh, git = _spec_gh(False), SpecGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"), spec_runner=lambda *a, **k: "")
    assert next(c for c in git.calls if c[:2] == ["worktree", "add"])[-1] == "origin/main"


def test_plain_plans_are_untouched_by_the_spec_runner():
    gh, strong = _gh(), []
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), spec_runner=strong.append)
    assert strong == []


def test_pr_body_carries_the_plan_comment_not_the_spec_material():
    gh = _spec_gh(False)
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", SpecGit(), Path("/repo"), spec_runner=lambda *a, **k: "")
    body = gh.opened[0][2]
    assert "spec: specs/120-thing" in body and "SPEC-BODY" not in body


UNVERIFIED = '{"criteria": [{"item": "e", "status": "unverified", "evidence": "could not run"}]}'


def test_unverified_items_burn_a_fix_pass_and_pass_when_verified():
    """Unverified is executable work — the fixer runs the verification the checker could not."""
    gh, runs = _gh(), []
    checker = _checker(UNVERIFIED, MET)
    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: runs.append(p) or "", FakeGit(), Path("/repo"), checker=checker
    )
    assert len(runs) == 2 and "unverified" in runs[1] and checker.calls == [False, False]
    assert pr == 501 and bool(converged)


def test_unverified_residual_after_the_fix_pass_fails_closed():
    gh, runs = _gh(), []
    pr, converged = implement.implement_item(
        gh,
        gh.issue(4),
        lambda p, c, w, **k: runs.append(p) or "",
        FakeGit(),
        Path("/repo"),
        checker=_checker(UNVERIFIED, UNVERIFIED),
    )
    assert len(runs) == 2 and pr == 501 and not converged
    assert "UNRESOLVED" in gh.opened[0][2] and "unverified" in gh.opened[0][2]


def test_unmet_items_still_trigger_the_fix_pass():
    gh, runs = _gh(), []
    _, converged = implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: runs.append(p) or "", FakeGit(), Path("/repo"), checker=_checker(UNMET, MET)
    )
    assert len(runs) == 2 and bool(converged)


def test_convergence_checker_prompt_demands_executed_tests():
    assert "read-only: change nothing" in implement.CHECK_PROMPT
    assert "run every planned test" in implement.CHECK_PROMPT


def test_checker_prompt_skips_post_merge_items_and_supports_extra_instructions(monkeypatch):
    monkeypatch.setenv("FACTORY_CHECK_EXTRA_INSTRUCTIONS", "Run extra platform suite X.")
    prompt = implement._check_prompt(870, "PLAN-TEXT")
    assert 'Do not rate anything under "Maintainer\nverification after merge"' in prompt
    assert "Run extra platform suite X." in prompt
    assert prompt.rstrip().endswith('command result"}]}')
    assert "PLAN-TEXT" in prompt


def test_convergence_counts_keep_unmet_and_unverified_apart():
    def conv(*statuses):
        return implement.Convergence(tuple({"item": str(i), "status": s} for i, s in enumerate(statuses)))

    assert conv("met", "met").summary == "met 2/2" and conv("met", "met")
    assert conv("met", "unverified").summary == "met 1/2 (1 unverified)" and not conv("met", "unverified")
    assert conv("met", "unmet", "unverified", "unverified").summary == "met 1/4 (1 unmet, 2 unverified)"
    assert conv("met", "nonsense").unmet == 1
    assert implement.Convergence().summary == "not assessed" and not implement.Convergence()


def test_with_convergence_replaces_the_section_or_adds_one():
    met = implement.Convergence(({"item": "a", "status": "met", "evidence": "t"},))
    harness = "Closes #4\n\n## Plan convergence — UNRESOLVED (x)\n\n| Plan item | Status | Evidence |\n|---|---|---|\n| a | unmet | y |\n\nFactory-built from the approved plan:\n\nPLAN"
    out = implement.with_convergence(harness, met)
    assert "UNRESOLVED" not in out and "| a | met | t |" in out and "| a | unmet |" not in out
    assert out.startswith("Closes #4") and out.endswith("Factory-built from the approved plan:\n\nPLAN")

    agent_body = "Closes #4\n\n## What\n- a thing\n"
    out = implement.with_convergence(agent_body, met)
    assert out.startswith(agent_body.rstrip()) and out.count("## Plan convergence") == 1 and "| a | met | t |" in out
    assert implement.with_convergence(out, met) == out


def test_manual_verification_plan_still_closes_and_carries_the_section():
    gh = _gh()
    gh.comment(4, "**Plan** (classification: build, size: s)\n\nChange foo.py\n\n"
                  "## Maintainer verification after merge\n\n- Roll the lane containers once idle.")
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"))
    body = gh.opened[0][2]
    assert body.startswith("Closes #4") and "## Maintainer verification after merge" in body


def test_plan_without_manual_verification_still_closes_the_issue():
    gh = _gh()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"))
    assert gh.opened[0][2].startswith("Closes #4")


def test_retained_worktree_is_reused_and_only_removed_after_the_pr(tmp_path):
    """Retention policy: a failed build's worktree is the resume point. The next cycle reuses it
    as-is (no reset), and removes it only after the branch is pushed and the PR exists."""
    retained = tmp_path / "factory-4" / "wt"
    retained.mkdir(parents=True)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git = _gh(), FakeGit(worktrees=listing)
    seen = {}

    def runner(prompt, cwd, write, **kw):
        seen["cwd"] = cwd
        return "done"

    pr, _ = implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert pr == 501 and seen["cwd"] == retained
    assert not any(c[:2] == ["worktree", "add"] for c in git.calls)
    assert ["worktree", "remove", "--force", str(retained)] in git.calls


def test_failed_worktree_cleanup_never_deletes_an_orca_workspace_parent(tmp_path):
    workspace = tmp_path / "example-repo"
    retained = workspace / "factory-4"
    sibling = workspace / "Factory"
    retained.mkdir(parents=True)
    sibling.mkdir()
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git = _gh(), FakeGit(worktrees=listing, remove_failures=1)
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: "", git, Path("/repo"))
    assert ["worktree", "remove", "--force", str(retained)] in git.calls
    assert retained.is_dir() and sibling.is_dir()


def test_resumed_worktree_prompt_carries_the_resume_preamble(tmp_path):
    """A resume session must be told what survived the previous run, or it reads the inherited
    state as untrusted, re-verifies from scratch, stalls, and gets dismantled (the #870 rework)."""
    retained = tmp_path / "factory-4" / "wt"
    retained.mkdir(parents=True)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git = _gh(), FakeGit(worktrees=listing, dirty=" M staged.py", commits="2")
    seen = {}

    def runner(prompt, cwd, write, **kw):
        seen.update(p=prompt, resume=kw.get("resume_prompt"))

    implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert seen["p"].startswith("RESUMED BUILD:")
    assert "staged.py" in seen["p"]
    assert "Do NOT re-verify it from scratch" in seen["p"]
    assert "Implement the approved plan" in seen["p"].split("RESUMED BUILD:", 1)[1]
    assert seen["p"].rstrip().endswith("FACTORY-BUILD-DONE on its own line.")
    assert seen["resume"].startswith("RESUMED BUILD:") and "staged.py" in seen["resume"]
    assert "Continue the approved plan in this thread" in seen["resume"]
    assert "FACTORY-BUILD-DONE" in seen["resume"] and "Implement the approved plan" not in seen["resume"]


def _resumable(tmp_path, **kw):
    retained = tmp_path / "factory-4" / "wt"
    retained.mkdir(parents=True)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    return _gh(), FakeGit(worktrees=listing, dirty=" M staged.py", commits="2", **kw)


def test_resume_rebases_the_retained_branch_onto_fresh_origin_main_before_the_agent_runs(tmp_path):
    """#870: the Windows test lane refuses a branch that lacks origin/main, and the agent read that as 'needs a push'."""
    gh, git = _resumable(tmp_path)
    order = []
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: order.append("agent"), git, Path("/repo"))
    rebase = next(i for i, c in enumerate(git.calls) if c[:3] == ["rebase", "--autostash", "origin/main"])
    assert rebase == min(i for i, c in enumerate(git.calls) if c[:1] == ["rebase"])


def test_resume_rebase_conflict_does_not_fail_the_build_the_agent_is_told_to_resolve_it(tmp_path):
    gh, git = _resumable(tmp_path, rebase_conflict=True)
    seen = {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), git, Path("/repo"))
    assert ["rebase", "--abort"] in git.calls
    assert "rebasing it conflicts" in seen["p"] and "git rebase origin/main" in seen["p"]
    assert "Merge conflict in app/x.py" in seen["p"]


def test_fresh_build_prompt_has_no_resume_preamble(tmp_path):
    gh, git = _gh(), FakeGit()
    seen = {}

    def runner(prompt, cwd, write, **kw):
        seen.update(p=prompt, **kw)

    implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert not seen["p"].startswith("RESUMED BUILD:")
    assert "resume_prompt" not in seen


def test_failed_build_with_unsaved_work_retains_its_worktree_for_resume(tmp_path):
    retained = tmp_path / "factory-4" / "wt"
    retained.mkdir(parents=True)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git = _gh(), FakeGit(worktrees=listing, dirty=" M progress.py")

    def failing(prompt, cwd, write, **kw):
        raise RuntimeError("agent produced no commits")

    with pytest.raises(RuntimeError, match="agent produced no commits"):
        implement.implement_item(gh, gh.issue(4), failing, git, Path("/repo"))
    assert gh.opened == []
    assert not any(c[:2] == ["worktree", "remove"] for c in git.calls)


def test_failed_empty_build_auto_cleans_its_worktree(tmp_path):
    """A failed build whose tree is clean and whose branch has nothing origin lacks holds no
    resumable work: auto-cleanup instead of parking an idle worktree in Orca (the #859 case)."""
    gh, git = _gh(), FakeGit(dirty="", branch_exists=False)

    def failing(prompt, cwd, write, **kw):
        raise RuntimeError("agent produced no commits")

    with pytest.raises(RuntimeError, match="agent produced no commits"):
        implement.implement_item(gh, gh.issue(4), failing, git, Path("/repo"))
    assert gh.opened == []
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert ["worktree", "remove", "--force", adds[0][5]] in git.calls


def test_failed_build_after_fresh_create_does_not_crash_on_the_deleted_branch(tmp_path):
    """#870: a fresh create deletes the branch pointer (OrcaWorktrees runs git branch -D), so the
    retention check in the finally hits rev-parse on a ref that no longer exists. Real git RAISES
    on that; the check must treat a missing branch as nothing-unsaved, not crash the close-out."""
    gh, git = _gh(), FakeGit(dirty="", branch_exists=False)

    def failing(prompt, cwd, write, **kw):
        raise RuntimeError("agent produced no commits")

    with pytest.raises(RuntimeError, match="no commits"):
        implement.implement_item(gh, gh.issue(4), failing, git, Path("/repo"))
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert ["worktree", "remove", "--force", adds[0][5]] in git.calls


def test_stale_worktree_registration_gone_falls_back_to_prune(tmp_path):
    """A branch registration whose directory is gone is not a resume point: prune and rebuild."""
    gh, git = _gh(), FakeGit(worktrees="worktree /gone/wt\nHEAD a\nbranch refs/heads/factory/issue-4\n")
    pr, _ = implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert pr == 501 and ["worktree", "prune"] in git.calls
    assert not any("/gone/wt" in c for c in git.calls if c[0] == "worktree" and c[1] == "remove")


def test_branch_with_unsaved_commits_is_rebuilt_not_reset():
    """A branch with commits neither origin nor base have is the only copy of that work: rebuilding
    its worktree checks the branch out as-is, never --force -B resets it."""
    gh, git = _gh(), FakeGit(branch_exists=True, unsaved="2")
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert len(adds) == 1 and adds[0][3] == "factory/issue-4" and "--force" not in adds[0] and "-B" not in adds[0]


def test_branch_without_unsaved_work_is_still_reset_to_base():
    gh, git = _gh(), FakeGit(branch_exists=True, unsaved="0")
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert len(adds) == 1 and "--force" in adds[0] and "-B" in adds[0]


def test_hook_modified_files_are_committed_after_one_retry():
    gh, git = _gh(), FakeGit(dirty="M a.py\n", commit_failures=1, hook_fixes=True)
    pr, _ = implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert pr == 501
    assert len([c for c in git.calls if c[:2] == ["commit", "-m"]]) == 2
    assert len([c for c in git.calls if c[:2] == ["add", "-A"]]) == 2


def test_hook_failure_without_modification_still_fails_the_build():
    gh, git = _gh(), FakeGit(dirty="M a.py\n", commit_failures=2)
    with pytest.raises(RuntimeError, match="git commit failed"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert len([c for c in git.calls if c[:2] == ["commit", "-m"]]) == 2


def test_pr_the_session_opened_itself_is_adopted_when_the_marker_is_missing():
    """The session pushed and opened its PR but never printed FACTORY-BUILD-DONE. The branch name is
    the deterministic link: adopt that PR instead of failing the build and opening a second one."""
    gh, git = _gh(), FakeGit()

    def runner(prompt, cwd, write, **kw):
        gh.prs["factory/issue-4"] = PullRequest(777, "factory/issue-4", checks_failing=False)
        raise RuntimeError("agent session term_x went idle without the FACTORY-BUILD-DONE marker after 2 nudges")

    pr, converged = implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert pr == 777 and not converged
    assert gh.opened == [] and gh.rewritten[0][0] == 777


def test_pr_opened_by_the_session_is_adopted_and_rewritten_with_closes(tmp_path):
    """#887: the session ran gh pr create itself; the harness's own create then failed 'already exists' twice and
    parked the issue. Adopt the PR and give it the harness body (Closes #N + convergence) instead."""
    gh, git = _gh(), FakeGit()

    def runner(prompt, cwd, write, **kw):
        gh.prs["factory/issue-4"] = PullRequest(888, "factory/issue-4", checks_failing=False)
        return "done FACTORY-BUILD-DONE"

    pr, _ = implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"))
    assert pr == 888 and gh.opened == []
    assert gh.rewritten[0][0] == 888 and "Closes #4" in gh.rewritten[0][2]


def test_pr_body_is_a_briefing_with_a_verification_record_for_the_lane_head():
    gh, git = _gh(), FakeGit()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"), checker=_checker(MET))
    body = gh.opened[0][2]
    assert "## Why" in body and "Change foo.py" in body and "## Verification" in body
    assert f"Verified commit: {HEAD}" in body and "Result: ISSUES" in body
    assert f"- `push-gate` — passed — {HEAD[:7]}" in body
    assert "- `plan convergence check` — passed" in body
    assert "- decision trail was not written" in body


def test_decision_trail_is_cited_and_its_review_flags_go_under_not_checked(tmp_path, monkeypatch):
    monkeypatch.setattr(implement, "TRAIL_ROOT", tmp_path)
    gh, git, seen = _gh(), FakeGit(), {}

    def runner(prompt, cwd, write, **kw):
        seen["prompt"] = prompt
        (tmp_path / "4.tsv").write_text("ts\tphase\tdecision\twhy\tevidence\tresult\n", encoding="utf-8")
        return ""

    checker = _checker(MET, "- no test for X\n- none")
    implement.implement_item(gh, gh.issue(4), runner, git, Path("/repo"), checker=checker)
    body = gh.opened[0][2]
    assert str(tmp_path / "4.tsv") in seen["prompt"] and "Keep a decision trail" in seen["prompt"]
    assert f"Trail: {tmp_path / '4.tsv'}" in body
    assert "- trail review: no test for X" in body and "trail review: none" not in body


def test_briefing_stays_under_forty_lines_for_a_long_plan():
    gh = FakeGitHub()
    gh.seed(4, "Build it", [labels.PROPOSED, labels.APPROVED])
    gh.comment(4, "**Plan** (classification: build, size: s)\n\n" + "\n".join(f"step {i}" for i in range(80)))
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"))
    assert briefing_line_count(gh.opened[0][2]) <= MAX_BRIEFING_LINES


class _Build:
    """Stand-in for orca_workers.IssueBuild: the worker state implement_item consults."""

    def __init__(self, in_flight=False, questions=()):
        self._in_flight, self._questions = in_flight, list(questions)

    def in_flight(self):
        return self._in_flight

    def questions(self):
        return self._questions


def _in_flight(prompt, cwd, write):
    raise implement.BuildInFlight("ctx_1")


def test_a_started_worker_leaves_the_fresh_worktree_and_the_claim_in_place():
    gh, git = _gh(), FakeGit(dirty="", branch_exists=False)
    with pytest.raises(implement.BuildInFlight):
        implement.implement_item(gh, gh.issue(4), _in_flight, git, Path("/repo"), build=_Build())
    assert gh.opened == []
    assert not any(c[:2] == ["worktree", "remove"] for c in git.calls)


def test_a_worktree_with_a_live_worker_gets_no_resume_note_and_no_rebase(tmp_path):
    gh, git = _resumable(tmp_path)
    with pytest.raises(implement.BuildInFlight):
        implement.implement_item(gh, gh.issue(4), _in_flight, git, Path("/repo"), build=_Build(in_flight=True))
    assert not any(c[:1] == ["rebase"] for c in git.calls)


def test_a_pr_the_worker_opened_does_not_end_the_wait_for_its_report():
    gh = _gh()
    gh.prs["factory/issue-4"] = PullRequest(77, "factory/issue-4", checks_failing=False)
    with pytest.raises(implement.BuildInFlight):
        implement.implement_item(gh, gh.issue(4), _in_flight, FakeGit(), Path("/repo"), build=_Build(in_flight=True))


def test_unanswered_worker_questions_are_listed_in_the_pr_body():
    gh = _gh()
    implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), build=_Build(questions=["Keep the old API?"])
    )
    body = gh.opened[0][2]
    assert "## Open questions / assumptions" in body and "- Keep the old API?" in body


def test_no_questions_no_section():
    gh = _gh()
    implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", FakeGit(), Path("/repo"), build=_Build())
    assert "Open questions" not in gh.opened[0][2]


class _RemoteGit(FakeGit):
    """origin has the branch, so fetch_branch succeeds the way it does for a pushed PR."""

    def __call__(self, args, cwd):
        if args[:1] == ["ls-remote"]:
            return f"refs/heads/{args[3]}\n"
        return super().__call__(args, cwd)


def _pr_gh(body="Closes #4\n\n## What\n- agent text\n"):
    gh = _gh()
    gh.prs["factory/issue-4"] = PullRequest(77, "factory/issue-4", checks_failing=False)
    gh.pr_texts[77] = ("Agent title", body)
    return gh


def test_existing_pr_is_checked_on_its_pushed_head_and_the_table_goes_into_its_body():
    """A PR already on the branch used to return 'unconverged' without any check."""
    gh, git, prompts = _pr_gh(), _RemoteGit(), []

    def checker(prompt, cwd, write):
        prompts.append((prompt, write, str(cwd)))
        return MET

    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("no build for an existing PR"), git, Path("/repo"), checker=checker
    )
    assert pr == 77 and bool(converged) and converged.summary == "met 1/1"
    add = next(c for c in git.calls if c[:2] == ["worktree", "add"])
    assert add[2:3] == ["--detach"] and add[-1] == "origin/factory/issue-4"
    assert prompts[0][1] is False and "Plan-convergence check for issue #4" in prompts[0][0]
    assert ["worktree", "remove", "--force", add[3]] in git.calls
    assert not any(c[0] in ("push", "commit") for c in git.calls)
    assert gh.opened == [] and gh.rewritten[0][:2] == (77, "Agent title")
    assert "| a | met | t.py::t |" in gh.rewritten[0][2] and gh.rewritten[0][2].startswith("Closes #4")


def test_existing_pr_with_an_unmet_item_reports_the_real_counts():
    gh, repairs = _pr_gh(), []
    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: repairs.append(p) or "", _RemoteGit(), Path("/repo"), checker=_checker(UNMET)
    )
    assert pr == 77 and not converged and converged.summary == "met 0/1 (1 unmet)"
    assert len(repairs) == 1 and "does not satisfy" in repairs[0]
    assert "UNRESOLVED" in gh.rewritten[0][2]


def test_existing_pr_whose_check_fails_is_not_assessed_and_its_body_is_left_alone():
    gh = _pr_gh()

    def boom(prompt, cwd, write, **kw):
        raise RuntimeError("provider down")

    for checker in (boom, _checker("garbage"), None):
        pr, converged = implement.implement_item(
            gh, gh.issue(4), lambda *a, **k: pytest.fail("no build"), _RemoteGit(), Path("/repo"), checker=checker
        )
        assert pr == 77 and converged.summary == "not assessed"
    assert not hasattr(gh, "rewritten")


def test_a_worker_build_reports_the_gaps_without_a_second_worker_or_losing_the_table():
    """The worker already reported: a fix pass would start a second one (IssueBuild.run raises), and that raise used
    to turn the whole check into 'unavailable'. The first result stands in the PR body."""
    gh, calls = _gh(), []

    def runner(prompt, cwd, write, **kw):
        calls.append(prompt)
        if len(calls) > 1:
            raise RuntimeError("no second worker mid-settle")
        return ""

    pr, converged = implement.implement_item(
        gh, gh.issue(4), runner, FakeGit(), Path("/repo"), checker=_checker(UNMET), build=_Build()
    )
    assert len(calls) == 1 and converged.summary == "met 0/1 (1 unmet)"
    assert "| b\\|c | unmet | no test |" in gh.opened[0][2]


def _repair_git(**kw):
    """Origin has the branch; `unsaved` is the rev-list count of origin/<branch>..HEAD (what the repair added)."""

    class Git(_RemoteGit):
        pass

    return Git(**kw)


def test_fix_prompt_asks_for_the_marker_the_pane_waits_for():
    """The fix session's honest final message ('I did not close the one open gap') had no marker, so the
    pane read it as a stall and held for the orchestrator."""
    assert implement.FIX_PROMPT.rstrip().endswith("on its own line: the pane waits for that marker and reads silence as a stall.")
    assert "FACTORY-BUILD-DONE" in implement.FIX_PROMPT and "Maintainer verification after merge" in implement.FIX_PROMPT


def test_existing_pr_with_unmet_items_gets_one_repair_pass_then_a_recheck_and_the_new_table():
    gh, git, runs = _pr_gh(), _repair_git(unsaved="2", dirty=" M t.cs"), []

    def runner(prompt, cwd, write, **kw):
        runs.append((prompt, str(cwd), write))
        return ""

    pr, converged = implement.implement_item(
        gh, gh.issue(4), runner, git, Path("/repo"), checker=_checker(UNMET, MET)
    )
    assert pr == 77 and bool(converged) and converged.summary == "met 1/1"
    assert len(runs) == 1 and runs[0][2] is True
    assert "does not satisfy" in runs[0][0] and "b|c" in runs[0][0] and "FACTORY-BUILD-DONE" in runs[0][0]
    assert ["rebase", "--autostash", "origin/factory/issue-4"] in git.calls
    assert any(c[:1] == ["commit"] and "close plan gaps" in c[-1] for c in git.calls)
    assert ["push", "origin", "factory/issue-4"] in git.calls
    assert gh.opened == [] and len(gh.rewritten) == 1
    assert "| a | met |" in gh.rewritten[0][2] and "UNRESOLVED" not in gh.rewritten[0][2]
    add = next(c for c in git.calls if c[:2] == ["worktree", "add"] and "-B" in c)
    assert add[2:5] == ["--force", "-B", "factory/issue-4"] and add[-1] == "origin/factory/issue-4"
    assert ["worktree", "remove", "--force", add[5]] in git.calls


def test_repair_uses_the_retained_worktree_and_leaves_it_in_place(tmp_path):
    retained = tmp_path / "factory-4" / "wt"
    retained.mkdir(parents=True)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git, seen = _pr_gh(), _repair_git(worktrees=listing, unsaved="1"), []
    implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: seen.append(str(c)) or "", git, Path("/repo"), checker=_checker(UNMET, MET)
    )
    assert seen == [str(retained)]
    assert not any(c[:2] == ["worktree", "add"] and "-B" in c for c in git.calls)
    assert ["worktree", "remove", "--force", str(retained)] not in git.calls


def test_repair_that_changes_nothing_keeps_the_first_result_and_pushes_nothing():
    gh, git = _pr_gh(), _repair_git()
    pr, converged = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"), checker=_checker(UNMET)
    )
    assert not converged and converged.summary == "met 0/1 (1 unmet)"
    assert not any(c[0] == "push" for c in git.calls) and "UNRESOLVED" in gh.rewritten[0][2]


def test_a_repair_that_fails_never_fails_the_lane_or_loses_the_check():
    gh = _pr_gh()

    def boom(prompt, cwd, write, **kw):
        raise RuntimeError("agent session went idle")

    pr, converged = implement.implement_item(
        gh, gh.issue(4), boom, _repair_git(), Path("/repo"), checker=_checker(UNMET)
    )
    assert pr == 77 and converged.summary == "met 0/1 (1 unmet)" and "UNRESOLVED" in gh.rewritten[0][2]


@pytest.mark.parametrize(
    ("build", "check", "summary"),
    [
        pytest.param(None, MET, "## Plan convergence\n", id="fully_met"),
        pytest.param(_Build(), UNMET, "## Plan convergence — UNRESOLVED", id="owned_by_a_worker"),
    ],
)
def test_existing_pr_that_is_fully_met_or_owned_by_a_worker_is_not_repaired(build, check, summary):
    gh, git = _pr_gh(), _repair_git()

    implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("no repair"), git, Path("/repo"), checker=_checker(check), build=build
    )

    assert gh.opened == []
    assert not any(call[0] in ("commit", "push") for call in git.calls)
    [(number, _title, body)] = gh.rewritten
    assert number == 77 and summary in body


def test_build_prompts_support_extra_exec_rules(monkeypatch):
    monkeypatch.setenv("FACTORY_EXEC_EXTRA_RULES", "Run custom preflight check.")
    gh, git = _gh(), FakeGit()
    seen = {}
    implement.implement_item(gh, gh.issue(4), lambda p, c, w, **k: seen.setdefault("p", p), git, Path("/repo"))
    assert "Run custom preflight check." in seen["p"]


def _write_completed_session(tmp_path, monkeypatch, worktree: Path) -> None:
    import json

    from orca_factory import pane

    sessions = tmp_path / "sessions"
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    log_dir = sessions / ("--" + str(worktree).strip("/").replace("/", "-") + "--")
    log_dir.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"message": {"role": "assistant", "content": [{"type": "text", "text": "FACTORY-BUILD-DONE"}]}})
    (log_dir / "2026-12-14T23-20-40-049Z_prev.jsonl").write_text(line + "\n", encoding="utf-8")


def test_resumed_completed_build_skips_agent_and_opens_pr_directly(tmp_path, monkeypatch):
    retained = tmp_path / "factory-4"
    retained.mkdir(parents=True)
    _write_completed_session(tmp_path, monkeypatch, retained)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"
    gh, git = _gh(), FakeGit(worktrees=listing, commits="2")

    pr, _ = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("completed build must not re-run agent"), git, Path("/repo")
    )
    assert pr == 501
    assert ["push", "origin", "factory/issue-4"] in git.calls


def test_resumed_build_rebased_onto_newer_main_force_pushes_with_lease_instead_of_rebasing_stale_origin(
    tmp_path, monkeypatch
):
    retained = tmp_path / "factory-4"
    retained.mkdir(parents=True)
    _write_completed_session(tmp_path, monkeypatch, retained)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"

    class StaleRemoteGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return "abc\trefs/heads/factory/issue-4\n"
            if args[:2] == ["rev-list", "--count"] and args[2] == "origin/factory/issue-4..origin/main":
                self.calls.append(list(args))
                return "2"
            if args[:2] == ["rev-list", "--count"] and args[2] == "HEAD..origin/main":
                self.calls.append(list(args))
                return "0"
            return super().__call__(args, cwd)

    gh, git = _gh(), StaleRemoteGit(worktrees=listing, commits="2")
    pr, _ = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("completed build must not re-run agent"), git, Path("/repo")
    )
    assert pr == 501
    assert ["rebase", "origin/factory/issue-4"] not in git.calls
    assert ["push", "--force-with-lease", "origin", "factory/issue-4"] in git.calls


def test_remote_ahead_of_head_falls_back_to_rebase_instead_of_lease_push(tmp_path, monkeypatch):
    retained = tmp_path / "factory-4"
    retained.mkdir(parents=True)
    _write_completed_session(tmp_path, monkeypatch, retained)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"

    class RemoteAheadGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                self.calls.append(list(args))
                return "abc\trefs/heads/factory/issue-4\n"
            if args[:2] == ["rev-list", "--count"] and args[2] == "origin/factory/issue-4..origin/main":
                self.calls.append(list(args))
                return "2"
            if args[:2] == ["rev-list", "--count"] and args[2] == "HEAD..origin/main":
                self.calls.append(list(args))
                return "0"
            if args[:2] == ["cherry", "HEAD"] and args[2] == "origin/factory/issue-4":
                self.calls.append(list(args))
                return "+ deadbeef\n"
            return super().__call__(args, cwd)

    gh, git = _gh(), RemoteAheadGit(worktrees=listing, commits="2")
    pr, _ = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: pytest.fail("completed build must not re-run agent"), git, Path("/repo")
    )
    assert pr == 501
    assert ["rebase", "origin/factory/issue-4"] in git.calls
    assert ["push", "--force-with-lease", "origin", "factory/issue-4"] not in git.calls
    assert ["push", "origin", "factory/issue-4"] in git.calls


def test_publish_rebase_conflict_aborts_rebase_so_worktree_never_stays_detached():
    class PublishConflictGit(FakeGit):
        def __call__(self, args, cwd):
            if args[:1] == ["ls-remote"]:
                return "abc\trefs/heads/factory/issue-4\n"
            return super().__call__(args, cwd)

    gh, git = _gh(), PublishConflictGit(rebase_conflict=True)
    with pytest.raises(RuntimeError, match="CONFLICT"):
        implement.implement_item(gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"))
    assert ["rebase", "--abort"] in git.calls


def test_detached_mid_rebase_worktree_is_recovered_not_duplicated(tmp_path, monkeypatch):
    retained = tmp_path / "factory-4"
    retained.mkdir(parents=True)
    _write_completed_session(tmp_path, monkeypatch, retained)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\ndetached\n"

    class DetachedGit(FakeGit):
        def __call__(self, args, cwd):
            if args == ["symbolic-ref", "--short", "HEAD"]:
                self.calls.append(list(args))
                return "factory/issue-4" if ["rebase", "--abort"] in self.calls else ""
            return super().__call__(args, cwd)

    class FailCreateWorktrees:
        def create(self, branch, base, number):
            pytest.fail("must recover detached retained worktree instead of creating a duplicate")

        def link_pr(self, path, pr):
            pass

        def remove(self, path):
            pass

    gh, git = _gh(), DetachedGit(worktrees=listing, commits="2")
    pr, _ = implement.implement_item(
        gh,
        gh.issue(4),
        lambda *a, **k: pytest.fail("recovered completed build must not re-run agent"),
        git,
        Path("/repo"),
        worktrees=FailCreateWorktrees(),
    )
    assert pr == 501
    assert ["rebase", "--abort"] in git.calls


def test_unsaved_branch_is_never_deleted_by_orca_worktrees_create():
    class FailCreateWorktrees:
        def create(self, branch, base, number):
            pytest.fail("must not delete an unsaved branch via OrcaWorktrees.create")

        def link_pr(self, path, pr):
            pass

        def remove(self, path):
            pass

    gh, git = _gh(), FakeGit(branch_exists=True, unsaved="2")
    pr, _ = implement.implement_item(
        gh, gh.issue(4), lambda *a, **k: "", git, Path("/repo"), worktrees=FailCreateWorktrees()
    )
    assert pr == 501
    adds = [c for c in git.calls if c[:2] == ["worktree", "add"]]
    assert len(adds) == 1 and "--force" not in adds[0] and "-B" not in adds[0]


def test_resumed_completed_build_with_push_hook_failure_hands_error_to_agent_once(tmp_path, monkeypatch):
    retained = tmp_path / "factory-4"
    retained.mkdir(parents=True)
    _write_completed_session(tmp_path, monkeypatch, retained)
    listing = f"worktree /repo\nHEAD a\n\nworktree {retained}\nHEAD b\nbranch refs/heads/factory/issue-4\n"

    class HookFailsOnceGit(FakeGit):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.pushes = 0

        def __call__(self, args, cwd):
            if args[:1] == ["push"]:
                self.calls.append(list(args))
                self.pushes += 1
                if self.pushes == 1:
                    raise RuntimeError(
                        "git push origin failed: - hook id: check-assert-weakening\nFAIL assert-weakening W1"
                    )
                return ""
            return super().__call__(args, cwd)

    seen: list[str] = []
    gh, git = _gh(), HookFailsOnceGit(worktrees=listing, commits="2")
    pr, _ = implement.implement_item(
        gh, gh.issue(4), lambda p, c, w, **k: seen.append(p) or "done", git, Path("/repo")
    )
    assert pr == 501
    assert len(seen) == 1
    assert "check-assert-weakening" in seen[0]


def test_remote_behind_base_allows_lease_push_after_real_git_rebase_and_blocks_remote_only_commit(tmp_path):
    import subprocess

    def run_git(cwd: Path, *args: str) -> str:
        res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True, timeout=30)
        return res.stdout.strip()

    origin = tmp_path / "origin.git"
    origin.mkdir()
    run_git(origin, "init", "--bare", "-b", "main")
    repo = tmp_path / "repo"
    run_git(tmp_path, "clone", str(origin), str(repo))
    run_git(repo, "config", "user.email", "t@example.com")
    run_git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    run_git(repo, "add", "a.txt")
    run_git(repo, "commit", "-m", "base")
    run_git(repo, "push", "-u", "origin", "main")
    run_git(repo, "checkout", "-b", "factory/issue-4")
    (repo / "b.txt").write_text("work\n", encoding="utf-8")
    run_git(repo, "add", "b.txt")
    run_git(repo, "commit", "-m", "feat: work")
    run_git(repo, "push", "-u", "origin", "factory/issue-4")
    run_git(repo, "checkout", "main")
    (repo / "m.txt").write_text("main moved\n", encoding="utf-8")
    run_git(repo, "add", "m.txt")
    run_git(repo, "commit", "-m", "feat: main")
    run_git(repo, "push", "origin", "main")
    run_git(repo, "checkout", "factory/issue-4")
    run_git(repo, "rebase", "origin/main")
    assert implement._remote_behind_base(implement.subprocess_git, repo, "factory/issue-4", "origin/main") is True
    other = tmp_path / "other"
    run_git(tmp_path, "clone", "-b", "factory/issue-4", str(origin), str(other))
    run_git(other, "config", "user.email", "t@example.com")
    run_git(other, "config", "user.name", "Test")
    (other / "c.txt").write_text("remote only\n", encoding="utf-8")
    run_git(other, "add", "c.txt")
    run_git(other, "commit", "-m", "feat: remote only")
    run_git(other, "push", "origin", "factory/issue-4")
    run_git(repo, "fetch", "origin", "factory/issue-4")
    assert implement._remote_behind_base(implement.subprocess_git, repo, "factory/issue-4", "origin/main") is False


def test_unmounted_empty_worktree_directory_is_ignored_and_rebuilt_from_branch(tmp_path):
    empty_dir = tmp_path / "factory-4"
    empty_dir.mkdir()
    listing = f"worktree /repo\nHEAD a\n\nworktree {empty_dir}\nHEAD b\nbranch refs/heads/factory/issue-4\n"

    class UnmountedDirGit(FakeGit):
        def __call__(self, args, cwd):
            if args == ["rev-parse", "--git-dir"] and Path(cwd) == empty_dir:
                self.calls.append(list(args))
                raise RuntimeError("git rev-parse --git-dir failed: fatal: not a git repository")
            return super().__call__(args, cwd)

    git = UnmountedDirGit(worktrees=listing, branch_exists=True, unsaved="1")
    assert implement._worktree_for_branch(git, Path("/repo"), "factory/issue-4", number=4) is None
    implement._clear_branch_holders(git, Path("/repo"), "factory/issue-4")
    assert ["worktree", "remove", "--force", str(empty_dir)] in git.calls
    assert ["worktree", "prune"] in git.calls
