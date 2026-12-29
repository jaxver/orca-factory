from __future__ import annotations

from pathlib import Path

import pytest

from orca_factory import _pr_body_rules as pr_body_lint
from orca_factory import github, implement, pr_body

CODE = ["tools/factory/pr_body.py"]
GOOD = {
    "What changed": "- Adds the composer.",
    "Why": "Issue #9: factory bodies fail lint.",
    "Decisions": "none: follows the house template",
    "Affected behaviour": "none: no runtime behaviour change",
    "Verification": "`python -m pytest tools/tests/test_factory_pr_body.py -q` passed.",
    "Not verified / risks": "Live gh was not exercised.",
    "Refs": "#9",
}


class Recorder:
    def __init__(self, responses=None):
        self.calls = []
        self.responses = responses or {}

    def __call__(self, args, input_text=None):
        self.calls.append(list(args))
        for key, value in self.responses.items():
            if key in " ".join(args):
                return value
        return ""


def _with(**changes):
    return {**GOOD, **changes}


def test_full_form_body_passes_the_lint():
    body = pr_body.compose(GOOD, CODE)
    assert pr_body_lint.lint(body, CODE) == []
    assert pr_body.require_compliant(body, CODE) is None


def test_docs_only_change_gets_the_compact_form():
    body = pr_body.compose(GOOD, ["specs/1/spec.md"])
    assert "## Decisions" not in body and "## Verification" in body
    pr_body.require_compliant(body, ["specs/1/spec.md"])


def test_missing_verification_evidence_is_rejected():
    body = pr_body.compose(_with(Verification="Looks fine to me."), CODE)
    with pytest.raises(ValueError, match="Verification: names no evidence"):
        pr_body.require_compliant(body, CODE)


def test_empty_section_is_rejected():
    body = pr_body.compose(_with(Decisions=""), CODE)
    with pytest.raises(ValueError, match="Decisions: section is empty"):
        pr_body.require_compliant(body, CODE)


def test_scaffold_placeholder_is_rejected():
    body = pr_body.compose(_with(Decisions="<fill in: list each decision>"), CODE)
    with pytest.raises(ValueError, match="placeholder"):
        pr_body.require_compliant(body, CODE)


def test_refs_without_an_issue_or_reason_is_rejected():
    body = pr_body.compose(_with(Refs="see the thread"), CODE)
    with pytest.raises(ValueError, match="Refs"):
        pr_body.require_compliant(body, CODE)


def test_convergence_refresh_keeps_the_lint_passing():
    body = pr_body.compose(GOOD, CODE) + "\n## Plan convergence\n\n| Plan item | Status | Evidence |\n|---|---|---|\n| a | unmet | y |\n\n"
    met = implement.Convergence(({"item": "a", "status": "met", "evidence": "t"},))
    refreshed = implement.with_convergence(body, met)
    assert "| a | met | t |" in refreshed
    pr_body.require_compliant(refreshed, CODE)


def test_open_pr_refuses_before_gh_runs():
    rec = Recorder()
    with pytest.raises(ValueError, match="not compliant"):
        github.GitHub(rec).open_pr("factory/issue-9", "t", "## What changed\n\nx\n", paths=CODE)
    assert not any(call[:2] == ["pr", "create"] for call in rec.calls)


def test_set_pr_refuses_before_gh_runs():
    rec = Recorder()
    with pytest.raises(ValueError, match="not compliant"):
        github.GitHub(rec).set_pr(9, "t", "## What changed\n\nx\n", paths=CODE)
    assert not any(call[:2] == ["pr", "edit"] for call in rec.calls)


def test_open_pr_with_a_compliant_body_creates_the_pr():
    rec = Recorder({"pr create": "https://github.com/o/r/pull/9"})
    assert github.GitHub(rec).open_pr("factory/issue-9", "t", pr_body.compose(GOOD, CODE), paths=CODE) == 9


def test_changed_paths_reads_the_branch_diff():
    seen = []

    def git(args, cwd):
        seen.append((args, cwd))
        return "tools/factory/pr_body.py\n\nspecs/1/spec.md\n"

    assert pr_body.changed_paths(git, Path("/w"), "origin/main") == ["tools/factory/pr_body.py", "specs/1/spec.md"]
    assert seen == [(["diff", "--name-only", "origin/main...HEAD"], Path("/w"))]


def test_convergence_table_is_capped_so_a_long_plan_cannot_grow_the_body():
    criteria = [{"item": f"item {n}", "status": "met", "evidence": "x"} for n in range(40)]
    rows = implement.convergence_table(criteria).splitlines()
    assert len(rows) == 2 + implement.MAX_CONVERGENCE_ROWS + 1
    assert "28 more plan items not listed here" in rows[-1]


def test_a_non_compliant_body_parks_the_issue_without_crashing_the_cycle():
    from factory_fakes import FakeGitHub

    from orca_factory import labels, tick

    gh = FakeGitHub()
    gh.seed(1, "bad body", [labels.PROPOSED, labels.APPROVED])

    def implement_fn(issue):
        raise ValueError("PR body is not compliant: Verification: names no evidence")

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement_fn)
    assert gh.labels(1) == {labels.HUMAN}
    assert report.failures[0][2].startswith("PR body is not compliant")
