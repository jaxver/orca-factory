"""One implementer run: approved plan -> branch -> agent build -> real PR."""

from __future__ import annotations

import base64
import contextlib
import logging
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from orca_factory import _push_gate as agent_push_gate
from orca_factory import _shared, config, github, labels, pane, plan
from orca_factory import _verification_record as verification_record
from orca_factory import pr_body as body_composer
from orca_factory.classify import session_text
from orca_factory.github import FACTORY_BRANCH_PREFIX, SPEC_BRANCH_PREFIX

logger, Git = logging.getLogger(__name__), Callable[[list[str], Path], str]

_SHARED_EXEC_RULES = "Keep a decision trail at {trail}: record each decision point (phase, decision, why, evidence path or commit SHA, result).\n\n{task_rules}\n\nCI close-out is not yours: once {done_unit}, the factory opens the PR and the repository's\nreview/repair workflows run the mandatory checks on it. Do NOT arm CI watchers (ci_poll or equivalents)\non your own branch or PR, do not poll gh run status, and do not wait on CI before ending the\nsession — the build ends at the last green local test run, then FACTORY-BUILD-DONE. Waiting on a\nwatcher parks the session idle; the pane runner reads idle-without-marker as a stalled build and\ndismantles it.{exec_extra}{extra}"
PROMPT = "Implement the approved plan for backlog issue #{number}: {title}\n\nIssue:\n{body}\n\nApproved plan:\n{plan}\n\n" + _SHARED_EXEC_RULES.format(
    trail="{trail}",
    exec_extra="{exec_extra}",
    task_rules="Work the plan's Tasks in order (a plan without Tasks is one task). For each task: write its tests first and watch\nthem fail, make them pass, run the focused tests, then commit it with a conventional commit message. Update every\nitem under \"Docs to update\". Follow AGENTS.md. Do not push and do not open a PR; the factory does that.",
    done_unit="the plan's commits exist",
    extra=" If a focused test of yours is flaky-red locally, rerun it; never defer the verdict\nto CI.\nStay inside the plan. If the code contradicts the plan (a named file or symbol is missing or behaves differently,\na decision it cites says otherwise, or any \"Stop conditions\" item occurs), STOP and ask in this session instead of\nimprovising; the factory records the question on the issue and a later run continues from the answer. Ask the\nsame way for any maintainer decision the plan does not cover.\n\nWhen every task is complete and committed (or a stop condition fired), end your final message with exactly\nFACTORY-BUILD-DONE on its own line.",
)
SPEC_PROMPT = "Implement the factory-written spec for backlog issue #{number}: {title}\n\nIssue:\n{body}\n\nThe approved plan comment points at the spec directory {spec_dir}: spec.md (what and why), plan.md (how) and\ntasks.md (the ordered work). Read all three first; they are the contract, the issue text above is context.\n\n{plan}\n\n" + _SHARED_EXEC_RULES.format(
    trail="{trail}",
    exec_extra="{exec_extra}",
    task_rules="Work through tasks.md in order. For each task: write its tests first and watch them fail, make them pass, run the\nfocused tests, then commit it with a conventional commit message. Check each task off in tasks.md as you finish it.\nUpdate every doc the plan names. Follow AGENTS.md. Do not push and do not open a PR; the factory does that.",
    done_unit="tasks.md is done",
    extra="\n\nPARALLEL LANES (required wherever tasks allow it): tasks marked [P] that touch disjoint files go to separate\nsubagents on the Haiku model, one lane per task group, each given its exact tasks, files, tests and the rules above.\nYou, the main session, own sequencing, shared contracts, integration, conflict resolution and the final test run;\ntasks that share files or state run sequentially. Review each lane's commits before moving on. Do not change the\nfiles in {spec_dir}: if the code contradicts the spec, STOP and ask.\n\nStay inside the spec. If the code contradicts it (a named file or symbol is missing or behaves differently, an ADR\nit cites says otherwise), STOP and ask in this session instead of improvising; the maintainer is notified.",
)
CHECK_PROMPT = "Plan-convergence check for issue #{number}, in the current worktree (read-only: change nothing).\n\nCompare the work on this branch (`git diff origin/main...HEAD` and the commits) with the approved plan below.\nRead the diff and commit list, and run every planned test that exists in this environment.\nNever edit, stage or commit anything in the worktree - the check is read-only.\nFor every bullet under \"Acceptance Criteria\", every test under \"Tests\", every task under \"Tasks (ordered)\" and every\nitem under \"Docs to update\", decide whether the branch satisfies it. Do not rate anything under \"Maintainer\nverification after merge\": that happens after the merge and is not part of this check.\n{check_extra}\nApproved plan:\n{plan}\n\nAnswer with ONE JSON object: {{\"criteria\": [{{\"item\": \"short text\", \"status\": \"met\" | \"unmet\" | \"unverified\",\n\"evidence\": \"file:line, test name or command result\"}}]}}"
FIX_PROMPT = "The plan-convergence check found plan items that this branch does not satisfy:\n{gaps}\n\nClose each gap following the same rules (tests first, focused tests, conventional commit). If one cannot be closed\ninside the plan, say why in your final message instead of improvising. Plan items that belong after the merge\n(\"Maintainer verification after merge\") are not gaps. When every gap is closed, or explained, end your final message\nwith exactly FACTORY-BUILD-DONE on its own line: the pane waits for that marker and reads silence as a stall."
TRAIL_PROMPT = "Review the decision trail at {trail} for issue #{number}. Read-only: change nothing.\n\nThe trail is a TSV of the decisions a build agent made (ts, phase, decision, why, evidence, result). Flag only what a\nreviewer must check: decisions with weak or missing evidence, verification claimed without proof, risky or\nscope-creeping choices. One line per flag starting with \"- \", nothing else; answer \"- none\" when there is nothing to flag."

VENV, WORKTREE_ROOT, TRAIL_ROOT = config.default_python_venv(), config.default_worktree_root(), config.default_trail_root()
WHY_LINES, _SPEC_MATERIAL_LIMIT, MAX_CONVERGENCE_ROWS, _NETWORK = 12, 30_000, 12, {"push", "fetch", "ls-remote"}
COMPLETES_BRANCH, _SECTION, _BUILT_FROM = re.compile(r"^Completes branch (\S+)", re.MULTILINE), re.compile(r"^## Plan convergence[^\n]*\n\n(?:[^\n]+\n?)+\n*", re.MULTILINE), "Factory-built from the approved plan:"

def git_env(token: str, base: Mapping[str, str]) -> dict[str, str]:
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {**base, "GIT_CONFIG_COUNT": "2", "GIT_CONFIG_KEY_0": "credential.helper", "GIT_CONFIG_VALUE_0": "", "GIT_CONFIG_KEY_1": "http.https://github.com/.extraheader", "GIT_CONFIG_VALUE_1": f"AUTHORIZATION: basic {encoded}"}

redact = lambda text, token: text.replace(token, "***") if token else text

def subprocess_git(args: list[str], cwd: Path) -> str:
    token, env = None, github.sanitized_env(os.environ)
    if args[0] in _NETWORK:
        token = github.bot_token(os.environ, Path(__file__).resolve().parents[2] / ".env.credentials")
        env = git_env(token, env)
    timeout = 600 if args[0] in {"commit", "push", "rebase", "fetch", "worktree"} else 120
    try:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False, env=env, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(redact(f"git {' '.join(args[:2])} timed out after {exc.timeout}s", token)) from exc
    if r.returncode != 0:
        detail = "\n".join(p.strip() for p in (r.stdout, r.stderr) if p.strip())
        filtered = "\n".join(line for line in detail.splitlines() if "Passed" not in line and "Skipped" not in line)[-1500:]
        raise RuntimeError(redact(f"git {' '.join(args[:2])} failed: {filtered}", token))
    return r.stdout

def fetch_branch(git: Git, repo_root: Path, branch: str) -> bool:
    if not git(["ls-remote", "--heads", "origin", branch], repo_root).strip():
        return False
    git(["fetch", "origin", f"+refs/heads/{branch}:refs/remotes/origin/{branch}"], repo_root)
    return True

def _spec_material(worktree: Path, spec_dir: str) -> str:
    return "\n\n".join(f"### {spec_dir}/{n}\n\n{p.read_text(encoding='utf-8')[:_SPEC_MATERIAL_LIMIT]}" for n in ("tasks.md", "spec.md") if (p := worktree / spec_dir / n).is_file())

def run_push_gate(worktree: Path, base: str) -> None:
    code, messages = agent_push_gate.run_gate(worktree, base=base)
    if code:
        raise RuntimeError("push gate failed; not pushing:\n" + "\n".join(messages))

def link_venv(repo_root: Path, worktree: Path) -> None:
    if (s := repo_root / VENV).is_dir() and (t := worktree / VENV).parent.is_dir() and not t.exists():
        t.symlink_to(s)

def _plan(gh, number: int) -> str:
    if body := _shared.last_comment(gh, number, labels.PLAN_COMMENT_PREFIX, labels.CARRIED_PLAN_PREFIX):
        return body
    raise RuntimeError(f"no posted plan comment on issue #{number}")

def _criteria(output: str) -> list[dict] | None:
    verdict = plan.last_json(session_text(output), "criteria")
    return [c for c in items if isinstance(c, dict)] if isinstance(items := (verdict.get("criteria") if verdict else None), list) else None

_gaps = lambda criteria: [c for c in criteria if c.get("status") != "met"]

def convergence_table(criteria: list[dict] | None) -> str:
    if criteria is None:
        return "UNRESOLVED — the convergence check did not return a usable result; the plan is not discharged."
    rows = ["| Plan item | Status | Evidence |", "|---|---|---|", *("| " + " | ".join(str(c.get(k, "")).replace("|", "\\|").replace("\n", " ") for k in ("item", "status", "evidence")) + " |" for c in criteria[:MAX_CONVERGENCE_ROWS])]
    if len(criteria) > MAX_CONVERGENCE_ROWS:
        rows.append(f"| {len(criteria) - MAX_CONVERGENCE_ROWS} more plan items not listed here | | |")
    return "\n".join(rows)

@dataclass(frozen=True)
class Convergence:
    criteria: tuple[dict, ...] | None = None
    total = property(lambda self: len(self.criteria or ()))
    met = property(lambda self: sum(1 for c in self.criteria or () if c.get("status") == "met"))
    unverified = property(lambda self: sum(1 for c in self.criteria or () if c.get("status") == "unverified"))
    unmet = property(lambda self: self.total - self.met - self.unverified)
    __bool__ = lambda self: self.criteria is not None and self.met == self.total
    summary = property(lambda self: "not assessed" if self.criteria is None else (f"met {self.met}/{self.total}" + (f" ({', '.join(f'{n} {nm}' for n, nm in ((self.unmet, 'unmet'), (self.unverified, 'unverified')) if n)})" if self.unmet or self.unverified else "")))
    section = lambda self: f"## Plan convergence{'' if self else ' — UNRESOLVED (the approved plan is not discharged)'}\n\n{convergence_table(None if self.criteria is None else list(self.criteria))}\n\n"

def with_convergence(body: str, conv: Convergence) -> str:
    sec = conv.section()
    out = _SECTION.sub(lambda _m: sec, body, count=1) if _SECTION.search(body) else (body.replace(_BUILT_FROM, f"{sec}{_BUILT_FROM}", 1) if _BUILT_FROM in body else f"{body.rstrip()}\n\n{sec}")
    return out.rstrip() + "\n" if out.endswith(sec) else out

_check_prompt = lambda number, plan_text: CHECK_PROMPT.format(number=number, plan=plan_text, branch=f"{FACTORY_BRANCH_PREFIX}{number}", check_extra=("\n" + v + "\n" if (v := config.default_check_extra_instructions()) else ""))
_gap_text = lambda criteria: "\n".join(f"- {c.get('item')}: {c.get('status')} ({c.get('evidence')})" for c in _gaps(criteria))

def _converge(runner, checker, issue, plan_text: str, worktree: Path, git: Git, publish: Callable[[], None], fix: bool = True) -> list[dict] | None:
    if checker is None:
        return None
    criteria = _criteria(checker(_check_prompt(issue.number, plan_text), worktree, False))
    if fix and criteria and _gaps(criteria):
        runner(FIX_PROMPT.format(gaps=_gap_text(criteria)), worktree, True)
        if git(["status", "--porcelain"], worktree).strip():
            _commit(git, worktree, f"fix: close plan gaps for #{issue.number}")
        publish()
        criteria = _criteria(checker(_check_prompt(issue.number, plan_text), worktree, False)) or criteria
    return criteria

def _trail_flags(checker, trail: Path, number: int, worktree: Path) -> list[str]:
    if checker is None or not trail.exists():
        return []
    try:
        answer = checker(TRAIL_PROMPT.format(trail=trail, number=number), worktree, False)
    except Exception:
        logger.exception("trail review unavailable for #%s", number)
        return ["review did not run"]
    return [flag for line in answer.splitlines() if line.startswith("- ") and (flag := line[2:].strip()).lower() != "none"]

def _pr_sections(issue, plan_text: str, git: Git, worktree: Path, base: str, data: dict) -> dict[str, str]:
    what = "\n".join(f"- {s}" for s in [l for l in git(["log", "--format=%s", f"{base}..HEAD"], worktree).splitlines() if l.strip()][:10]) or f"No commits beyond {base} yet."
    if scope := git(["diff", "--shortstat", f"{base}...HEAD"], worktree).strip():
        what += f"\n\nScope: {scope}."
    checks = "\n".join(f"- `{c['command']}` — {c['outcome']}{': ' + c['reason'] if c.get('reason') else ''} — {c.get('evidence', '')}" for c in data.get("checks", []))
    unchecked = "; ".join(data.get("not_checked", []))
    return {
        "What changed": what, "Why": f"Issue #{issue.number}: {issue.title}.\n\n" + "\n".join(plan_text.strip().splitlines()[:WHY_LINES]).rstrip(),
        "Decisions": f"The approved plan on #{issue.number} records the decisions; this body does not restate them.",
        "Affected behaviour": f"Defined by the approved plan on #{issue.number}; the commits under What changed show what was built.",
        "Verification": f"Machine-generated checks, copied from the verification record below (not human reasoning):\n\n{checks}",
        "Not verified / risks": "The factory does not record human review. " + (f"Not checked: {unchecked}." if unchecked else "Nothing else was recorded as unchecked."),
        "Refs": f"#{issue.number}, closed by the first line of this body.",
    }

def _record_data(git: Git, worktree: Path, base: str, criteria, trail: Path, flags: list[str]) -> tuple[dict, str]:
    head = git(["rev-parse", "HEAD"], worktree).strip()
    checks, not_checked = [{"command": "push-gate", "outcome": "passed", "evidence": head[:7]}], [] if trail.exists() else ["decision trail was not written"]
    if criteria is None:
        not_checked.append("plan convergence check did not run")
    else:
        gaps = _gaps(list(criteria))
        checks.append({"command": "plan convergence check", "outcome": "failed" if gaps else "passed", "reason": f"{len(gaps)} plan item(s) not met or unverified", "evidence": "convergence table in this PR body"})
        not_checked += [f"plan item {c.get('item')}: {c.get('status')}" for c in gaps]
    return {"checks": checks, "tests": [p for p in git(["diff", "--name-only", f"{base}...HEAD"], worktree).split() if "test" in p.lower()], "not_checked": not_checked + [f"trail review: {f}" for f in flags]}, head

def check_pr_head(gh, issue, checker, git: Git, repo_root: Path, branch: str) -> Convergence:
    plan_text = _plan(gh, issue.number)
    if not fetch_branch(git, repo_root, branch):
        raise RuntimeError(f"origin has no branch {branch}")
    git(["fetch", "origin", "main"], repo_root)
    worktree = _shared.mk_worktree(git, repo_root, WORKTREE_ROOT, "check-", branch, f"origin/{branch}", detach=True)
    try:
        link_venv(repo_root, worktree)
        if spec_dir := labels.spec_dir_of(plan_text):
            plan_text = f"{plan_text}\n\n{_spec_material(worktree, spec_dir)}".strip()
        criteria = _criteria(checker(_check_prompt(issue.number, plan_text), worktree, False))
        return Convergence(None if criteria is None else tuple(criteria))
    finally:
        _shared.rm_worktree(git, repo_root, worktree, managed_root=WORKTREE_ROOT)

def _repair_branch(runner, issue, gaps: str, git: Git, repo_root: Path, branch: str) -> bool:
    worktree = _worktree_for_branch(git, repo_root, branch)
    if owned := (worktree is None):
        worktree = _shared.mk_worktree(git, repo_root, WORKTREE_ROOT, "repair-", branch, f"origin/{branch}")
    try:
        link_venv(repo_root, worktree)
        git(["rebase", "--autostash", f"origin/{branch}"], worktree)
        runner(FIX_PROMPT.format(gaps=gaps), worktree, True)
        if git(["status", "--porcelain"], worktree).strip():
            _commit(git, worktree, f"fix: close plan gaps for #{issue.number}")
        if git(["rev-list", "--count", f"origin/{branch}..HEAD"], worktree).strip() in ("", "0"):
            return False
        run_push_gate(worktree, f"origin/{branch}")
        git(["push", "origin", branch], worktree)
        return True
    finally:
        if owned:
            _shared.rm_worktree(git, repo_root, worktree, managed_root=WORKTREE_ROOT)

def _assess_existing(gh, issue, pr: int, runner, checker, git: Git, repo_root: Path, branch: str, fix: bool) -> Convergence:
    if checker is None:
        return Convergence()
    try:
        conv = check_pr_head(gh, issue, checker, git, repo_root, branch)
    except Exception:
        logger.exception("convergence check unavailable for existing PR #%s", pr)
        return Convergence()
    if fix and conv.criteria and _gaps(list(conv.criteria)):
        try:
            if _repair_branch(runner, issue, _gap_text(list(conv.criteria)), git, repo_root, branch):
                conv = check_pr_head(gh, issue, checker, git, repo_root, branch)
        except Exception:
            logger.exception("repair pass for existing PR #%s did not finish", pr)
    if conv.criteria is not None:
        try:
            title, body = gh.get_pr(pr)
            gh.set_pr(pr, title, with_convergence(body, conv), paths=body_composer.changed_paths(git, repo_root, "origin/main", f"origin/{branch}"))
        except Exception:
            logger.exception("could not write the convergence table into PR #%s", pr)
    return conv

def _rebase_note(git: Git, worktree: Path) -> str:
    try:
        git(["rebase", "--autostash", "origin/main"], worktree)
        return ""
    except RuntimeError as exc:
        with contextlib.suppress(RuntimeError):
            git(["rebase", "--abort"], worktree)
        return f"origin/main moved since this branch was last built and rebasing it conflicts ({' '.join(str(exc).split())[:300]}). Run `git rebase origin/main` yourself and resolve the conflicts, keeping the plan's intent, before you run any tests."

class BuildInFlight(Exception):
    def __init__(self, dispatch: str):
        super().__init__(f"worker {dispatch} is building")
        self.dispatch = dispatch

def _scan_worktrees(git: Git, repo_root: Path, branch: str, expected_name: str | None = None) -> tuple[str | None, str | None]:
    holder = detached = path = None
    for line in git(["worktree", "list", "--porcelain"], repo_root).splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree "):]
        elif line.startswith("branch ") and path is not None and line[len("branch "):] == f"refs/heads/{branch}":
            holder = path
        elif line == "detached" and path is not None and expected_name is not None and Path(path).name == expected_name:
            detached = path
    return holder, detached

def _is_git_dir(path: Path, git: Git) -> bool:
    if not path.is_dir(): return False
    try: git(["rev-parse", "--git-dir"], path); return True
    except RuntimeError: return False

def _worktree_for_branch(git: Git, repo_root: Path, branch: str, number: int | None = None) -> Path | None:
    holder, detached = _scan_worktrees(git, repo_root, branch, f"factory-{number}" if number is not None else None)
    if holder: return wt if _is_git_dir(wt := Path(holder), git) else None
    if detached and _is_git_dir(wt := Path(detached), git):
        with contextlib.suppress(RuntimeError): git(["rebase", "--abort"], wt)
        with contextlib.suppress(RuntimeError):
            if git(["symbolic-ref", "--short", "HEAD"], wt).strip() == branch: return wt
    return None

def _rebase_or_abort(git: Git, worktree: Path, target: str) -> None:
    try: git(["rebase", target], worktree)
    except RuntimeError:
        with contextlib.suppress(RuntimeError): git(["rebase", "--abort"], worktree)
        raise

def _remote_behind_base(git: Git, worktree: Path, branch: str, base: str) -> bool:
    try: rm, hm, cherry = git(["rev-list", "--count", f"origin/{branch}..{base}"], worktree).strip(), git(["rev-list", "--count", f"HEAD..{base}"], worktree).strip(), git(["cherry", "HEAD", f"origin/{branch}"], worktree)
    except RuntimeError: return False
    return rm not in ("", "0") and hm in ("", "0") and not any(l.startswith("+") for l in cherry.splitlines())

def _resume_note(git: Git, worktree: Path) -> str:
    lines = ["RESUMED BUILD: this worktree carries work from a previous session for this same plan.", "The work below is yours to continue — it was committed or staged by the plan's earlier run.", "Do NOT re-verify it from scratch or restart the tasks it covers; audit only what the next task", "needs, then keep working the plan in order."]
    if staged := git(["status", "--porcelain"], worktree).strip(): lines += ["Staged/modified files present:", *(f"- {l}" for l in staged.splitlines()[:20])]
    if commits := git(["log", "--oneline", "-5"], worktree).strip(): lines += ["Existing commits on the branch (newest first):", *(f"- {c}" for c in commits.splitlines()[:5])]
    return "\n".join([*lines, ""])

def _continue_prompt(resume_note: str) -> str:
    return f"{resume_note}\nContinue the approved plan in this thread from where it stopped. Do not restart the plan or re-read code you already inspected. Finish the remaining tasks, run the checks, and end your final message with FACTORY-BUILD-DONE on its own line."

def _branch_has_unsaved_work(git: Git, repo_root: Path, branch: str, base: str) -> bool:
    try:
        if not git(["rev-parse", "--verify", branch], repo_root).strip(): return False
    except RuntimeError: return False
    try: has_origin = git(["rev-parse", "--verify", f"origin/{branch}"], repo_root).strip()
    except RuntimeError: has_origin = ""
    return git(["rev-list", "--count", f"origin/{branch}..{branch}" if has_origin else f"{base}..{branch}"], repo_root).strip() not in ("", "0")

def _clear_branch_holders(git: Git, repo_root: Path, branch: str) -> None:
    holder = _worktree_for_branch(git, repo_root, branch)
    if holder is None and (h := _scan_worktrees(git, repo_root, branch)[0]) and os.path.isdir(h): holder = Path(h)
    if holder is not None:
        try: git(["worktree", "remove", "--force", str(holder)], repo_root)
        except RuntimeError: logger.info("stale worktree %s already gone; pruning its metadata", holder)
    git(["worktree", "prune"], repo_root)

def _commit(git: Git, worktree: Path, message: str) -> None:
    git(["add", "-A"], worktree)
    try: git(["commit", "-m", message], worktree)
    except RuntimeError:
        if not git(["status", "--porcelain"], worktree).strip(): raise
        git(["add", "-A"], worktree); git(["commit", "-m", message], worktree)

def _prepare_worktree(git: Git, repo_root: Path, branch: str, base: str, number: int, worktrees, building: bool):
    resumed = _worktree_for_branch(git, repo_root, branch, number=number)
    resume_note = rebase_conflict = ""
    if resumed is not None:
        if not building:
            rebase_conflict = _rebase_note(git, resumed)
            resume_note = "\n\n".join(n for n in (_resume_note(git, resumed), rebase_conflict) if n)
        logger.info("resuming retained build worktree %s for #%s", resumed, number)
        return resumed, None, resumed, resume_note, rebase_conflict
    _clear_branch_holders(git, repo_root, branch)
    has_unsaved = _branch_has_unsaved_work(git, repo_root, branch, base)
    if (managed := worktrees.create(branch, base, number) if (worktrees is not None and not has_unsaved) else None) is not None:
        return managed, managed, None, resume_note, rebase_conflict
    wt = _shared.mk_worktree(git, repo_root, WORKTREE_ROOT, "factory-", branch, None if has_unsaved else base)
    if has_unsaved:
        rebase_conflict = _rebase_note(git, wt)
        resume_note = "\n\n".join(n for n in (_resume_note(git, wt), rebase_conflict) if n)
    return wt, None, None, resume_note, rebase_conflict

def implement_item(gh, issue, runner, git: Git, repo_root: Path, checker=None, spec_runner=None, worktrees=None, build=None) -> tuple[int, Convergence]:
    branch = f"{FACTORY_BRANCH_PREFIX}{issue.number}"
    if (existing := gh.pr_for_branch(branch)) is not None and not (build is not None and build.in_flight()):
        fixer = spec_runner if spec_runner is not None and labels.spec_dir_of(_plan(gh, issue.number)) else runner
        return existing.number, _assess_existing(gh, issue, existing.number, fixer, checker, git, repo_root, branch, fix=build is None)
    plan_text = comment_text = _plan(gh, issue.number)
    if (spec_dir := labels.spec_dir_of(plan_text)) and spec_runner is not None:
        runner = spec_runner
    base, m = "origin/main", COMPLETES_BRANCH.search(plan_text)
    if m and not spec_dir:
        bd = m.group(1).rstrip(".").removeprefix("origin/")
        if not fetch_branch(git, repo_root, bd):
            raise RuntimeError(f"plan completes {bd} but origin does not have it")
        base = f"origin/{bd}"
    spec_base, spec_branch = None, f"{SPEC_BRANCH_PREFIX}{issue.number}"
    if spec_dir and gh.pr_for_branch(spec_branch) is not None and fetch_branch(git, repo_root, spec_branch):
        base, spec_base = f"origin/{spec_branch}", git(["rev-parse", f"origin/{spec_branch}"], repo_root).strip()
    git(["fetch", "origin", "main"], repo_root)
    building = build is not None and build.in_flight()
    worktree, managed, resumed, resume_note, rebase_conflict = _prepare_worktree(git, repo_root, branch, base, issue.number, worktrees, building)
    link_venv(repo_root, worktree)
    trail, inflight, opened_pr = TRAIL_ROOT / f"{issue.number}.tsv", False, False
    try:
        if spec_dir:
            plan_text = f"{plan_text}\n\n{_spec_material(worktree, spec_dir)}".strip()
            prompt = SPEC_PROMPT.format(number=issue.number, title=issue.title, body=issue.body, plan=plan_text, spec_dir=spec_dir, trail=trail, exec_extra=("\n\n" + v if (v := config.default_exec_extra_rules()) else ""))
        else:
            prompt = PROMPT.format(number=issue.number, title=issue.title, body=issue.body, plan=plan_text, trail=trail, exec_extra=("\n\n" + v if (v := config.default_exec_extra_rules()) else ""))
        if resume_note:
            prompt = f"{resume_note}\n\n{prompt}"
        resume_prompt = _continue_prompt(resume_note) if resume_note else None
        def run_builder(bp: str, rp: str | None = None) -> None:
            nonlocal inflight
            try:
                runner(bp, worktree, True, **({"resume_prompt": rp} if rp is not None else {}))
            except BuildInFlight:
                inflight = True
                raise
            except RuntimeError:
                if (adopted := gh.pr_for_branch(branch)) is None:
                    raise
                logger.warning("session for #%s ended without the marker but PR #%s exists; adopting", issue.number, adopted.number)
        def finalize_commits() -> None:
            if git(["status", "--porcelain"], worktree).strip():
                _commit(git, worktree, (f"feat: implement #{issue.number} " + issue.title)[:100])
            if git(["rev-list", "--count", "origin/main..HEAD"], worktree).strip() in ("", "0"):
                raise RuntimeError("agent produced no commits")
        def publish() -> None:
            force = False
            if fetch_branch(git, repo_root, branch):
                if resumed is not None and _remote_behind_base(git, worktree, branch, base):
                    force = True
                else:
                    _rebase_or_abort(git, worktree, f"origin/{branch}")
            if base.startswith("origin/") and base != "origin/main" and fetch_branch(git, repo_root, base.removeprefix("origin/")):
                _rebase_or_abort(git, worktree, base)
            run_push_gate(worktree, base)
            git(["push", "--force-with-lease", "origin", branch] if force else ["push", "origin", branch], worktree)
        if resumed is not None and not building and not rebase_conflict and pane._session_complete(worktree) and (bool(git(["status", "--porcelain"], worktree).strip()) or git(["rev-list", "--count", "origin/main..HEAD"], worktree).strip() not in ("", "0")):
            logger.info("retained build worktree %s for #%s already finished; settling without re-running agent", worktree, issue.number)
            finalize_commits()
            try:
                publish()
            except RuntimeError as exc:
                if not any(mk in str(exc) for mk in ("push gate failed", "hook id:", "pre-push", "FAIL ")):
                    raise
                run_builder(f"The previous build finished with FACTORY-BUILD-DONE, but pushing failed a local gate/hook:\n{exc}\n\nFix only this failure, commit it, and end with FACTORY-BUILD-DONE.\n\n{prompt}")
                finalize_commits()
                publish()
        else:
            run_builder(prompt, resume_prompt)
            finalize_commits()
            publish()
        try:
            criteria = _converge(runner, checker, issue, plan_text, worktree, git, publish, fix=build is None)
        except Exception:
            logger.exception("convergence check unavailable; marking the PR unresolved")
            criteria = None
        converged = Convergence(None if criteria is None else tuple(criteria))
        if spec_base is not None and gh.pr_for_branch(spec_branch) is not None:
            fetch_branch(git, repo_root, spec_branch)
            if git(["rev-parse", f"origin/{spec_branch}"], repo_root).strip() != spec_base:
                raise RuntimeError(f"spec branch {spec_branch} advanced while the build ran; rerun after the spec PR settles (the build for issue #{issue.number} is against the older spec)")
        convergence = converged.section() if checker is not None else ""
        if base != "origin/main" and not spec_dir:
            convergence += f"Completes {base}.\n\n"
        if asked := (build.questions() if build is not None else []):
            convergence += "## Open questions / assumptions\n\nThe builder asked these and nobody answered; it kept going on its own judgement:\n\n" + "\n".join(f"- {q}" for q in asked) + "\n\n"
        data, head = _record_data(git, worktree, base, converged.criteria, trail, _trail_flags(checker, trail, issue.number, worktree))
        record = verification_record.render(data, str(trail) if trail.exists() else "none", f"factory lane #{issue.number}")
        paths = body_composer.changed_paths(git, worktree, base)
        pr_text = verification_record.upsert(f"Closes #{issue.number}\n\n{body_composer.compose(_pr_sections(issue, comment_text, git, worktree, base, data), paths).rstrip()}\n\n{convergence}", record, head)
        if (session_pr := gh.pr_for_branch(branch)) is not None:
            gh.set_pr(session_pr.number, f"{issue.title} (#{issue.number})", pr_text, paths=paths)
            pr = session_pr.number
        else:
            pr = gh.open_pr(branch, f"{issue.title} (#{issue.number})", pr_text, paths=paths)
        gh.comment(issue.number, f"PR #{pr} opened from the approved plan.")
        if managed is not None:
            worktrees.link_pr(worktree, pr)
        opened_pr = True
        return pr, converged
    finally:
        resumable = not opened_pr and not inflight and (bool(git(["status", "--porcelain"], worktree).strip()) or _branch_has_unsaved_work(git, repo_root, branch, base))
        if inflight:
            logger.info("worker building for #%s in %s; worktree stays", issue.number, worktree)
        elif resumable:
            logger.warning("build for #%s failed; build worktree retained at %s for resume", issue.number, worktree)
        else:
            try:
                if managed is not None:
                    worktrees.remove(worktree)
                else:
                    git(["worktree", "remove", "--force", str(worktree)], repo_root)
            except Exception:
                logger.exception("worktree cleanup for #%s failed; removing %s directly", issue.number, worktree)
                if managed is not None:
                    shutil.rmtree(worktree, ignore_errors=True)
                elif worktree.parent.resolve().parent == WORKTREE_ROOT.resolve():
                    shutil.rmtree(worktree.parent, ignore_errors=True)
