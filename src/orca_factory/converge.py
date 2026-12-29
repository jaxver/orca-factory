"""Run the plan-convergence check on one issue's factory PR, outside a build.

    python -m orca_factory.converge <issue> [--write] [--model M] [--thinking T]

Fetches the PR head into a detached worktree, runs the same read-only check a build runs (reviewer model, the
with optional extra check instructions), prints the table and the counts. `--write` refreshes the "## Plan
convergence" section of the PR body. There is no fix pass: closing a gap is a build, so resume the issue.

Exit 0: every plan item met. 1: some item unmet or unverified, or no usable result. 2: nothing to check.
"""

from __future__ import annotations

import argparse
import os
import sys

from orca_factory import _shared, github, implement, oracles
from orca_factory import pr_body as body_composer
from orca_factory._agent_runner import default_effort_for, resolve_model
from orca_factory.github import FACTORY_BRANCH_PREFIX
from orca_factory.tick import REVIEW_MODEL_DEFAULT, REVIEW_THINKING_DEFAULT, checker_runner


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check one factory PR against its approved plan.")
    parser.add_argument("issue", type=int)
    parser.add_argument("--write", action="store_true", help="refresh the PR body's Plan convergence section")
    parser.add_argument("--skip-oracles", action="store_true", help="skip executable verification oracles")
    parser.add_argument("--model", default=os.environ.get("FACTORY_REVIEW_MODEL", REVIEW_MODEL_DEFAULT))
    parser.add_argument("--thinking", default=None)
    args = parser.parse_args(argv)
    model = resolve_model(args.model) or args.model
    thinking = args.thinking or os.environ.get("FACTORY_REVIEW_THINKING") or default_effort_for(model, REVIEW_THINKING_DEFAULT)
    try:
        gh = github.build_github()
    except github.MissingTokenError as exc:
        print(f"factory converge aborted: {exc}", file=sys.stderr)
        return 2
    branch = f"{FACTORY_BRANCH_PREFIX}{args.issue}"
    pr = gh.pr_for_branch(branch)
    if pr is None:
        print(f"no open PR on {branch}: nothing to check", file=sys.stderr)
        return 2
    try:
        conv = implement.check_pr_head(
            gh,
            gh.get_issue(args.issue),
            checker_runner(model, thinking=thinking),
            implement.subprocess_git,
            github.REPO_ROOT,
            branch,
        )
    except RuntimeError as exc:
        print(f"factory converge failed: {exc}", file=sys.stderr)
        return 2
    print(conv.section().rstrip())
    print(f"[converge] #{args.issue} PR #{pr.number} {conv.summary}", file=sys.stderr, flush=True)
    need_pr_meta = (not args.skip_oracles) or (args.write and conv.criteria is not None)
    title, body, paths = "", "", []
    head_sha = ""
    if need_pr_meta:
        title, body = gh.get_pr(pr.number)
        head_sha = implement.subprocess_git(["rev-parse", f"origin/{branch}"], github.REPO_ROOT).strip()
        paths = body_composer.changed_paths(implement.subprocess_git, github.REPO_ROOT, "origin/main", head_sha or f"origin/{branch}")
    oracle_failed = False
    if not args.skip_oracles:
        try:
            worktree = _shared.mk_worktree(
                implement.subprocess_git, github.REPO_ROOT, implement.WORKTREE_ROOT,
                "oracle-", branch, head_sha, detach=True,
            )
            try:
                findings = oracles.run_executable_oracles(worktree, paths, pr_body=body, head_sha=head_sha)
            finally:
                _shared.rm_worktree(implement.subprocess_git, github.REPO_ROOT, worktree, managed_root=implement.WORKTREE_ROOT)
        except RuntimeError as exc:
            print(f"factory converge failed: {exc}", file=sys.stderr)
            return 2
        report = oracles.format_oracle_report(findings)
        if report:
            print(report, file=sys.stderr, flush=True)
        oracle_failed = any(finding.severity == "fail" for finding in findings)
    if args.write and conv.criteria is not None:
        try:
            gh.set_pr(pr.number, title, implement.with_convergence(body, conv), paths=paths)
        except ValueError as exc:
            print(f"factory converge failed: {exc}", file=sys.stderr)
            return 2
        print(f"[converge] PR #{pr.number} body updated", file=sys.stderr, flush=True)
    return 1 if (not conv or oracle_failed) else 0


if __name__ == "__main__":
    sys.exit(main())
