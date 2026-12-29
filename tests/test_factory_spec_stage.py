"""The spec stage: triage:spec -> headless speckit flow on factory/spec-<n> -> docs-only PR."""

import json
import re
import subprocess
from pathlib import Path

import pytest
from factory_fakes import FakeGitHub

from orca_factory import _shared, labels, spec

SMALL_SPEC = (
    "# Spec\n\n### User Story 1 - One (Priority: P1)\n\nGiven a, When b, Then c.\n\n- **FR-001**: MUST do it.\n"
)
LARGE_SPEC = SMALL_SPEC + "\n".join(f"\n### User Story {i} - More (Priority: P2)\n" for i in (2, 3))
CLEAN = {"critical": 0, "high": 0, "findings": []}
BRIEF = (
    f"{labels.SPEC_COMMENT_PREFIX} (kind: feature)\n\n## Why this needs a spec\n\nweights are a product call\n\n"
    "## Open decisions\n\n- Which dimensions count?\n\n## /speckit.specify\n\nRank setups by context."
)


def git(args, cwd):
    """Same contract as implement.subprocess_git, minus credentials: raises RuntimeError on failure."""
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=cwd, capture_output=True, text=True
    )
    if done.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])} failed: {done.stderr.strip()}")
    return done.stdout


@pytest.fixture
def repo(tmp_path, monkeypatch):
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    origin = tmp_path / "origin.git"
    git(["init", "-q", "--bare", "-b", "main", str(origin)], tmp_path)
    work = tmp_path / "work"
    git(["clone", "-q", str(origin), str(work)], tmp_path)
    (work / "specs" / "001-old").mkdir(parents=True)
    (work / "specs" / "001-old" / "spec.md").write_text("old\n", encoding="utf-8")
    (work / ".specify").mkdir()
    (work / ".specify" / "feature.json").write_text('{"feature_directory": "specs/001-old"}', encoding="utf-8")
    (work / "README.md").write_text("readme\n", encoding="utf-8")
    git(["add", "-A"], work)
    git(["commit", "-q", "-m", "seed"], work)
    git(["push", "-q", "origin", "HEAD:main"], work)
    return work


def _issue(gh, state=labels.SPEC, number=7, title="Rank items by similarity!"):
    gh.seed(number, title, [state], body="the issue body")
    gh.comment(number, BRIEF)
    return gh.issue(number)


class Session:
    """A fake model: each speckit step writes its artifact into the worktree it is given, like the real skills."""

    def __init__(self, spec_text=SMALL_SPEC, analysis=None, stray=None):
        self.prompts, self.spec_text, self.stray = [], spec_text, stray
        self.analysis = list(analysis if analysis is not None else [CLEAN])

    def __call__(self, prompt, cwd, write):
        self.prompts.append((prompt, write))
        cwd = Path(cwd)
        spec_dir = cwd / re.search(r"specs/\d{3}-[a-z0-9-]+", prompt).group(0)
        if "speckit-specify" in prompt:
            spec_dir.mkdir(parents=True, exist_ok=True)
            (spec_dir / "spec.md").write_text(self.spec_text, encoding="utf-8")
            (cwd / ".specify" / "feature.json").write_text('{"feature_directory": "changed"}', encoding="utf-8")
            if self.stray:
                (cwd / self.stray).write_text("stray\n", encoding="utf-8")
        elif "speckit-plan" in prompt:
            (spec_dir / "plan.md").write_text("## Data Written\n\nnone\n", encoding="utf-8")
        elif "speckit-tasks" in prompt:
            (spec_dir / "tasks.md").write_text("- [ ] T001 [P] do it\n", encoding="utf-8")
        elif "speckit-analyze" in prompt:
            return "report\n" + json.dumps(self.analysis.pop(0) if len(self.analysis) > 1 else self.analysis[0])
        return "done"


def _run(gh, repo, issue, writer=None, checker=None, plan_check=lambda path: None):
    writer = writer or Session()
    checker = checker or writer
    return spec.run_spec_item(gh, issue, writer, checker, git, repo, plan_check=plan_check), writer


def _tree(repo, ref):
    git(["fetch", "-q", "origin"], repo)
    return git(["ls-tree", "-r", "--name-only", ref], repo).split()


def test_small_spec_runs_the_whole_flow_and_is_dispatched_automatically(repo):
    gh = FakeGitHub()
    result, session = _run(gh, repo, _issue(gh))
    assert result.outcome == "ready" and result.size == "s" and result.auto
    assert result.spec_dir == "specs/002-rank-items-by-similarity"
    steps = [re.search(r"speckit-(\w+)", p).group(1) for p, _ in session.prompts]
    assert steps == ["specify", "clarify", "plan", "tasks", "analyze"]
    assert gh.labels(7) == {labels.PROPOSED, labels.SIZE_S, labels.APPROVED}
    plan_comment = gh.issue_comments(7)[-1]
    assert plan_comment.startswith(f"{labels.PLAN_COMMENT_PREFIX} (kind: feature, size: s, spec: {result.spec_dir})")
    assert labels.spec_dir_of(plan_comment) == result.spec_dir


def test_the_spec_pr_is_docs_only_and_never_closes_the_issue(repo):
    gh = FakeGitHub()
    result, _ = _run(gh, repo, _issue(gh))
    branch, title, body = gh.opened[0]
    assert branch == "factory/spec-7" and result.pr == 501
    assert "Closes" not in body and "#7" in body and "maintainer" in body.lower()
    files = _tree(repo, "origin/factory/spec-7")
    added = set(files) - set(_tree(repo, "origin/main"))
    assert added == {f"{result.spec_dir}/{n}" for n in ("spec.md", "plan.md", "tasks.md", "trace.yaml")}
    trace = git(["show", f"origin/factory/spec-7:{result.spec_dir}/trace.yaml"], repo)
    assert "requirements:" in trace
    assert "[skip ci]" not in git(["log", "-1", "--format=%s", "origin/factory/spec-7"], repo)
    assert not any(b.startswith("factory/issue-") for b, _, _ in gh.opened)


def test_the_shared_feature_pointer_is_restored_and_out_of_scope_edits_are_reverted(repo):
    gh = FakeGitHub()
    session = Session(stray="README.md")
    result, _ = _run(gh, repo, _issue(gh), session)
    show = lambda path: git(["show", f"origin/factory/spec-7:{path}"], repo)  # noqa: E731
    assert "001-old" in show(".specify/feature.json") and show("README.md") == "readme\n"
    assert "README.md" in gh.opened[0][2]


def test_large_spec_stops_after_clarify_for_the_maintainer(repo):
    gh = FakeGitHub()
    result, session = _run(gh, repo, _issue(gh), Session(spec_text=LARGE_SPEC))
    assert result.outcome == "review" and result.size == "l" and result.pr == 501 and not result.auto
    assert [re.search(r"speckit-(\w+)", p).group(1) for p, _ in session.prompts] == ["specify", "clarify"]
    assert labels.SPEC_REVIEW in gh.labels(7) and labels.SPEC not in gh.labels(7)
    assert labels.APPROVED not in gh.labels(7) and labels.PROPOSED not in gh.labels(7)
    assert "3 user stories" in gh.opened[0][2]
    assert _tree(repo, "origin/factory/spec-7").count(f"{result.spec_dir}/plan.md") == 0
    assert result.spec_dir in gh.issue_comments(7)[-1]


def test_too_many_open_clarifications_pause_even_a_small_spec(repo):
    gh = FakeGitHub()
    marks = "".join(f"\n- FR-9{i}: X [NEEDS CLARIFICATION: q{i}]" for i in range(4))
    result, session = _run(gh, repo, _issue(gh), Session(spec_text=SMALL_SPEC + marks))
    assert result.outcome == "review" and len(session.prompts) == 2
    assert "unresolved" in gh.opened[0][2]


def test_maintainer_approval_continues_the_large_spec_on_the_same_branch_and_pr(repo):
    gh = FakeGitHub()
    first, _ = _run(gh, repo, _issue(gh), Session(spec_text=LARGE_SPEC))
    gh.remove_labels(7, labels.WIP)
    gh.add_labels(7, labels.SPEC_APPROVED)
    resumed, session = _run(gh, repo, gh.issue(7), Session(spec_text=LARGE_SPEC))
    steps = [re.search(r"speckit-(\w+)", p).group(1) for p, _ in session.prompts]
    assert steps == ["plan", "tasks", "analyze"]
    assert resumed.outcome == "ready" and resumed.size == "l" and not resumed.auto and resumed.pr == first.pr
    assert len(gh.opened) == 1
    assert gh.labels(7) == {labels.PROPOSED, labels.SIZE_M}
    assert f"{first.spec_dir}/tasks.md" in _tree(repo, "origin/factory/spec-7")


def test_continuation_after_the_spec_pr_was_merged_starts_from_main(repo):
    gh = FakeGitHub()
    first, _ = _run(gh, repo, _issue(gh), Session(spec_text=LARGE_SPEC))
    git(["push", "-q", "origin", "origin/factory/spec-7:main"], repo)
    git(["push", "-q", "origin", ":factory/spec-7"], repo)
    gh.prs.clear()
    gh.remove_labels(7, labels.WIP)
    gh.add_labels(7, labels.SPEC_APPROVED)
    resumed, _ = _run(gh, repo, gh.issue(7), Session(spec_text=LARGE_SPEC))
    assert resumed.outcome == "ready" and len(gh.opened) == 2
    assert f"{first.spec_dir}/tasks.md" in _tree(repo, "origin/factory/spec-7")
    assert f"{first.spec_dir}/spec.md" in _tree(repo, "origin/main")


def test_critical_analysis_findings_get_one_fix_pass_then_a_second_look(repo):
    gh = FakeGitHub()
    dirty = {"critical": 1, "high": 0, "findings": ["FR-001 has no task"]}
    result, session = _run(gh, repo, _issue(gh), Session(analysis=[dirty, CLEAN]))
    assert result.outcome == "ready"
    steps = [re.search(r"speckit-(\w+)", p).group(1) for p, _ in session.prompts if "speckit-" in p]
    assert steps.count("analyze") == 2
    fix = [p for p, w in session.prompts if w and "FR-001 has no task" in p]
    assert len(fix) == 1


def test_still_critical_after_the_fix_pass_goes_to_a_maintainer_but_keeps_the_pr(repo):
    gh = FakeGitHub()
    dirty = {"critical": 2, "high": 0, "findings": ["contradiction"]}
    result, _ = _run(gh, repo, _issue(gh), Session(analysis=[dirty]))
    assert result.outcome == "human" and "critical" in result.reason
    assert labels.HUMAN in gh.labels(7) and labels.APPROVED not in gh.labels(7)
    assert gh.opened and "contradiction" in gh.opened[0][2]


def test_a_failing_plan_rules_check_is_fed_to_the_fix_pass(repo):
    gh = FakeGitHub()
    calls = iter(["DR-X missing from Acceptance Criteria", None])
    result, session = _run(gh, repo, _issue(gh), plan_check=lambda path: next(calls))
    assert result.outcome == "ready"
    assert any(w and "DR-X missing" in p for p, w in session.prompts)


def test_a_step_that_writes_nothing_fails_loudly_and_publishes_nothing(repo):
    gh = FakeGitHub()
    with pytest.raises(RuntimeError, match="spec.md"):
        _run(gh, repo, _issue(gh), lambda prompt, cwd, write: "done")
    assert gh.opened == [] and git(["ls-remote", "--heads", "origin", "factory/spec-7"], repo).strip() == ""


def test_a_retry_resumes_in_the_retained_spec_worktree_and_keeps_its_spec_dir(repo):
    gh = FakeGitHub()
    with pytest.raises(RuntimeError, match="spec.md"):
        _run(gh, repo, _issue(gh), lambda prompt, cwd, write: "done")
    result, _ = _run(gh, repo, _issue(gh))
    assert result.outcome == "ready" and result.spec_dir == "specs/002-rank-items-by-similarity"
    assert f"{result.spec_dir}/spec.md" in _tree(repo, "origin/factory/spec-7")


def test_numbers_skip_those_taken_by_main_and_by_open_spec_branches(repo):
    git(["checkout", "-q", "-b", "other"], repo)
    (repo / "specs" / "119-other").mkdir()
    (repo / "specs" / "119-other" / "spec.md").write_text("x\n", encoding="utf-8")
    git(["add", "-A"], repo)
    git(["commit", "-q", "-m", "other spec"], repo)
    git(["push", "-q", "origin", "other:factory/spec-3"], repo)
    gh = FakeGitHub()
    result, _ = _run(gh, repo, _issue(gh))
    assert result.spec_dir.startswith("specs/120-")


def test_the_headless_prompts_forbid_questions_branches_commits_and_invented_product_answers(repo):
    gh = FakeGitHub()
    _, session = _run(gh, repo, _issue(gh))
    first = session.prompts[0][0]
    for phrase in (
        "Never ask",
        "do not commit",
        "NEEDS CLARIFICATION",
        "Which dimensions count?",
        "Rank setups by context.",
    ):
        assert phrase in first
    assert all(w for p, w in session.prompts if "speckit-analyze" not in p)
    assert not [w for p, w in session.prompts if "speckit-analyze" in p][0]


def test_slug_is_short_lowercase_and_safe():
    assert spec.slugify("Rank laps, setups & entity browsers by similarity to the selected context") == (
        "rank-laps-setups-entity-browsers"
    )
    assert spec.slugify("???") == "feature"


def test_retained_worktree_outside_factory_root_leaves_parent_and_siblings_untouched(repo, tmp_path):
    external_parent = tmp_path / "external-checkouts"
    sibling = external_parent / "sibling-checkout"
    sibling.mkdir(parents=True)
    sibling_file = sibling / "keep.txt"
    sibling_file.write_text("do not delete\n", encoding="utf-8")
    retained = external_parent / "spec-branch-wt"
    git(["worktree", "add", "-q", "-b", "factory/spec-7", str(retained), "origin/main"], repo)

    gh = FakeGitHub()
    result, _ = _run(gh, repo, _issue(gh))

    assert result.outcome == "ready"
    assert not retained.exists()
    assert external_parent.is_dir()
    assert sibling_file.read_text(encoding="utf-8") == "do not delete\n"


def test_rm_worktree_removes_only_empty_marked_factory_wrapper(repo, tmp_path):
    managed_root = tmp_path / "factory-root"
    wt_clean = _shared.mk_worktree(git, repo, managed_root, "spec-", "factory/clean-1", "origin/main")
    wrapper_clean = wt_clean.parent
    assert (wrapper_clean / _shared.FACTORY_WRAPPER_MARKER).is_file()
    _shared.rm_worktree(git, repo, wt_clean, managed_root=managed_root)
    assert not wt_clean.exists()
    assert not wrapper_clean.exists()

    wt_busy = _shared.mk_worktree(git, repo, managed_root, "spec-", "factory/busy-1", "origin/main")
    wrapper_busy = wt_busy.parent
    sibling_note = wrapper_busy / "keep-sibling.txt"
    sibling_note.write_text("keep\n", encoding="utf-8")
    _shared.rm_worktree(git, repo, wt_busy, managed_root=managed_root)
    assert not wt_busy.exists()
    assert wrapper_busy.is_dir()
    assert sibling_note.read_text(encoding="utf-8") == "keep\n"


def test_default_plan_check_is_optional_and_uses_timeout(tmp_path, monkeypatch):
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("# plan\n", encoding="utf-8")
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))

        class Done:
            returncode = 0
            stdout = ""
            stderr = ""

        return Done()

    monkeypatch.setattr(spec.subprocess, "run", fake_run)
    monkeypatch.delenv("FACTORY_PLAN_RULES_CMD", raising=False)
    assert spec.default_plan_check(plan_file) is None
    assert calls == []

    monkeypatch.setenv("FACTORY_PLAN_RULES_CMD", "python3 check_rules.py")
    assert spec.default_plan_check(plan_file) is None
    assert calls == [(["python3", "check_rules.py", str(plan_file)], {"capture_output": True, "text": True, "check": False, "timeout": 60})]

    def failing_run(cmd, **kwargs):
        class Done:
            returncode = 1
            stdout = "rule violation"
            stderr = ""

        return Done()

    monkeypatch.setattr(spec.subprocess, "run", failing_run)
    assert spec.default_plan_check(plan_file) == "rule violation"

    def timeout_run(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=60)

    monkeypatch.setattr(spec.subprocess, "run", timeout_run)
    assert "timed out after 60s" in (spec.default_plan_check(plan_file) or "")
