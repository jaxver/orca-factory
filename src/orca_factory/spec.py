"""The spec stage: a `triage:spec` feature -> headless speckit flow -> docs-only spec PR."""

from __future__ import annotations

import logging
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from orca_factory import _shared, labels, plan, spec_size
from orca_factory import pr_body as body_composer
from orca_factory.classify import session_text
from orca_factory.github import SPEC_BRANCH_PREFIX
from orca_factory.implement import WORKTREE_ROOT, Git, _worktree_for_branch, fetch_branch, link_venv

logger = logging.getLogger(__name__)
_SLUGIFY_RE, _RUN_SPEC_ITEM_RE, _SPEC_NUMBER = re.compile(r"[a-z0-9]+"), re.compile(r"\(kind: (\w+)\)"), re.compile(r"specs/(\d{3})-")
SPEC_CALLS, FEATURE_POINTER = 7, ".specify/feature.json"

HEADLESS = "You are running the {skill} skill headless in a factory worktree. Nobody can answer you.\nNever ask the user, never wait for input, and do not run create-new-feature.sh. Do not create or switch git\nbranches, and do not commit or push (the factory does that); extension hooks that commit are disabled.\nThe feature directory is FIXED: {spec_dir} ({pointer} already points at it). Write only inside {spec_dir}.\nWhere the skill would ask the user, decide: take the option grounded in the issue, the code, an ADR or an existing\nspec, and record it as an explicit Assumption stating its basis. Where nothing grounds an answer, do not invent\na product decision: leave a [NEEDS CLARIFICATION: question] marker. Follow AGENTS.md.\n\nIssue #{number}: {title}\n\n{issue_body}\n\nThe factory's triage flagged why this feature needs a spec:\n\n{brief}\n"
SPECIFY = HEADLESS + "\nTask: follow .agents/skills/speckit-specify/SKILL.md with $ARGUMENTS set to the feature description in the brief\nabove. Write {spec_dir}/spec.md from .specify/templates/spec-template.md. Each open decision in the brief must end\nup either settled with an Assumption that names its evidence, or as a [NEEDS CLARIFICATION] marker."
CLARIFY = HEADLESS + "\nTask: follow .agents/skills/speckit-clarify/SKILL.md on {spec_dir}/spec.md. Do not stop to ask the questions:\nfor each one, take its recommended answer when the issue, code, ADRs or existing specs support it and write it into\nthe Clarifications section with its basis; when they do not, keep the [NEEDS CLARIFICATION] marker."
PLAN = HEADLESS + "\nTask: follow .agents/skills/speckit-plan/SKILL.md for {spec_dir}. The plan must have a \"Data Written\" and an\n\"Acceptance Criteria\" section."
TASKS = HEADLESS + "\nTask: follow .agents/skills/speckit-tasks/SKILL.md for {spec_dir}. Mark tasks that touch disjoint files [P] so the\nimplementer can run them in parallel."
ANALYZE = "Read-only: change nothing. Follow .agents/skills/speckit-analyze/SKILL.md on {spec_dir} (spec.md, plan.md,\ntasks.md) for issue #{number}: {title}. Answer with ONE JSON object after your analysis:\n{{\"critical\": <count>, \"high\": <count>, \"findings\": [\"one line per CRITICAL or HIGH finding, with file and requirement id\"]}}\nCRITICAL means: a requirement with no task, a contradiction between artifacts, or a constitution/ADR violation."
FIX = "The checks on {spec_dir} found problems that block handing this spec to an implementer:\n{problems}\n\nClose each by editing spec.md, plan.md or tasks.md in {spec_dir} (and only there). Do not commit. Do not ask anyone:\nsettle from evidence, or leave a [NEEDS CLARIFICATION] marker. Issue #{number}: {title}"

@dataclass(frozen=True)
class SpecResult:
    outcome: str
    number: int
    title: str
    size: str | None = None
    pr: int | None = None
    spec_dir: str | None = None
    reason: str | None = None
    auto: bool = False
    reasons: list[str] = field(default_factory=list)

def slugify(title: str) -> str:
    return "-".join(_SLUGIFY_RE.findall(title.lower())[:5])[:40].strip("-") or "feature"

def _next_number(git: Git, repo_root: Path, own_branch: str) -> int:
    try:
        git(["fetch", "origin", "+refs/heads/factory/spec-*:refs/remotes/origin/factory/spec-*"], repo_root)
    except RuntimeError:
        pass
    refs = ["origin/main", *(r.strip() for r in git(["branch", "-r", "--list", "origin/factory/spec-*"], repo_root).splitlines() if r.strip() and r.strip() != f"origin/{own_branch}")]
    return max([0, *(int(m.group(1)) for ref in refs for m in _SPEC_NUMBER.finditer(git(["ls-tree", "--name-only", ref, "specs/"], repo_root)))]) + 1

def _scope(git: Git, worktree: Path, spec_dir: str) -> list[str]:
    git(["reset", "-q"], worktree)
    undone = []
    for line in git(["status", "--porcelain", "-uall"], worktree).splitlines():
        status, path = line[:2], line[3:].strip().strip('"')
        if path.startswith(f"{spec_dir}/"):
            continue
        if status == "??":
            (worktree / path).unlink(missing_ok=True)
        else:
            git(["checkout", "--", path], worktree)
        if path != FEATURE_POINTER:
            undone.append(path)
    return undone


def _retained_spec_dir(worktree: Path, slug: str) -> str | None:
    """The spec directory a previous failed attempt wrote in the retained worktree, if it is this title's."""
    matches = sorted((worktree / "specs").glob(f"???-{slug}")) if (worktree / "specs").is_dir() else []
    return f"specs/{matches[-1].name}" if matches and matches[-1].is_dir() else None


def _artifact(worktree: Path, spec_dir: str, name: str) -> Path:
    path = worktree / spec_dir / name
    if not path.is_file() or not path.read_text(encoding="utf-8").strip():
        raise RuntimeError(f"the {name.split('.')[0]} step did not write {spec_dir}/{name}")
    return path

def _step(runner, template: str, ctx: dict, worktree: Path, artifact: str | None = None) -> None:
    runner(template.format(**ctx), worktree, True)
    if artifact:
        _artifact(worktree, ctx["spec_dir"], artifact)

def default_plan_check(plan_path: Path) -> str | None:
    raw = os.environ.get("FACTORY_PLAN_RULES_CMD", "").strip()
    if not raw:
        return None
    cmd = [*shlex.split(raw), str(plan_path)]
    try:
        done = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=60)
    except subprocess.TimeoutExpired as exc:
        return f"plan rules check timed out after {exc.timeout}s"
    except OSError as exc:
        return f"plan rules check failed to run: {exc}"
    return None if done.returncode == 0 else (done.stdout + done.stderr).strip()[-800:] or "plan rules check failed"

def _problems(checker, ctx: dict, worktree: Path, plan_check) -> tuple[list[str], dict | None]:
    problems = [f"plan rules check: {f}"] if (f := plan_check(worktree / ctx["spec_dir"] / "plan.md")) else []
    verdict = plan.last_json(session_text(checker(ANALYZE.format(**ctx), worktree, False)), "critical")
    if verdict and int(verdict.get("critical") or 0) > 0:
        problems.append(f"{verdict['critical']} critical analysis finding(s): " + "; ".join(str(f) for f in verdict.get("findings") or []))
    return problems, verdict

def _plan_comment(kind: str, size: str, spec_dir: str, pr: int, analysis: dict | None) -> str:
    high = int((analysis or {}).get("high") or 0)
    check = ("analysis: 0 critical" + (f", {high} high (see the PR)" if high else "")) if analysis else "analysis unavailable"
    return f"{labels.PLAN_COMMENT_PREFIX} (kind: {kind}, size: {size}, spec: {spec_dir})\n\n## Summary\n\nBuild `{spec_dir}` exactly as its `tasks.md` orders it (tests first, one commit per task), against `spec.md` and `plan.md` in the same directory. The spec was written by the factory's spec stage ({check}) in PR #{pr}; that PR is docs-only and only the maintainer merges it."

def run_spec_item(gh, issue, runner, checker, git: Git, repo_root: Path, *, plan_check=default_plan_check) -> SpecResult:
    number, title, branch = issue.number, issue.title, f"{SPEC_BRANCH_PREFIX}{issue.number}"
    continuing = labels.SPEC_APPROVED in issue.labels
    if (brief := _shared.last_comment(gh, number, labels.SPEC_COMMENT_PREFIX)) is None:
        raise RuntimeError(f"no spec brief comment on issue #{number}")
    kind = m.group(1) if (m := _RUN_SPEC_ITEM_RE.search(brief)) else "feature"
    git(["fetch", "origin", "main"], repo_root)
    git(["worktree", "prune"], repo_root)
    retained = _worktree_for_branch(git, repo_root, branch)
    if continuing:
        if (spec_dir := next((d for c in reversed(gh.issue_comments(number)) if (d := labels.spec_dir_in_draft(c))), None)) is None:
            raise RuntimeError(f"no spec draft comment naming the spec directory on issue #{number}")
        base = f"origin/{branch}" if fetch_branch(git, repo_root, branch) else "origin/main"
    else:
        resume_dir = _retained_spec_dir(retained, slugify(title)) if retained is not None else None
        spec_dir, base = resume_dir or f"specs/{_next_number(git, repo_root, branch):03d}-{slugify(title)}", "origin/main"
    ctx = {"number": number, "title": title, "issue_body": issue.body, "brief": brief, "spec_dir": spec_dir, "pointer": FEATURE_POINTER}
    worktree = retained if retained is not None else _shared.mk_worktree(git, repo_root, WORKTREE_ROOT, "factory-spec-", branch, base)
    link_venv(repo_root, worktree)
    published = False
    try:
        (worktree / FEATURE_POINTER).parent.mkdir(parents=True, exist_ok=True)
        (worktree / FEATURE_POINTER).write_text(f'{{"feature_directory": "{spec_dir}"}}\n', encoding="utf-8")
        if not continuing:
            _step(runner, SPECIFY, {**ctx, "skill": "speckit-specify"}, worktree, "spec.md")
            _step(runner, CLARIFY, {**ctx, "skill": "speckit-clarify"}, worktree, "spec.md")
            size = spec_size.assess((worktree / spec_dir / "spec.md").read_text(encoding="utf-8"))
        else:
            size = spec_size.assess(_artifact(worktree, spec_dir, "spec.md").read_text(encoding="utf-8"))
        stop, analysis, problems = not continuing and (size.size == "l" or size.pause), None, []
        if not stop:
            _step(runner, PLAN, {**ctx, "skill": "speckit-plan"}, worktree, "plan.md")
            _step(runner, TASKS, {**ctx, "skill": "speckit-tasks"}, worktree, "tasks.md")
            problems, analysis = _problems(checker, ctx, worktree, plan_check)
            if problems:
                runner(FIX.format(problems="\n".join(f"- {p}" for p in problems), **ctx), worktree, True)
                problems, analysis = _problems(checker, ctx, worktree, plan_check)
        trace = worktree / spec_dir / "trace.yaml"
        if not trace.is_file():
            trace.write_text("# Filled by the implement stage: maps every FR/SC in spec.md to its verifying test.\nrequirements: {}\n", encoding="utf-8")
        undone = _scope(git, worktree, spec_dir)
        git(["add", "-A"], worktree)
        if git(["status", "--porcelain"], worktree).strip():
            git(["commit", "-m", f"docs(spec): {slugify(title)} for #{number}"], worktree)
        if git(["rev-list", "--count", f"{base}..HEAD"], worktree).strip() in ("", "0") and not continuing:
            raise RuntimeError("the spec stage produced no commits")
        git(["push", "--force-with-lease", "origin", branch], worktree)
        reasons = list(size.reasons) + ([f"{size.clarifications} unresolved [NEEDS CLARIFICATION] markers"] if size.pause else [])
        if (existing := gh.pr_for_branch(branch)) is not None:
            pr = existing.number
        else:
            paths = body_composer.changed_paths(git, worktree, "origin/main")
            reverted = f" Out-of-scope edits reverted: {', '.join(undone)}." if undone else ""
            sections = {
                "What changed": f"Spec files under `{spec_dir}`, written headless by the factory's spec stage. Docs only: only the maintainer merges this PR.{reverted}",
                "Why": f"Issue #{number}: {title}.", "Decisions": f"Size {size.size}; the findings and reasons are listed under Verification.",
                "Affected behaviour": "Docs only; no runtime behaviour changes.",
                "Verification": f"Machine-generated spec-stage output, not human review: the stage checked `{spec_dir}` against its plan and task checks." + "".join(f"\n- size: {r}" for r in reasons) + "".join(f"\n- unresolved: {p}" for p in problems),
                "Not verified / risks": "The factory does not record human review of the spec; the findings above are the stage's own.", "Refs": f"Refs #{number}",
            }
            pr = gh.open_pr(branch, f"spec: {title} (#{number})", body_composer.compose(sections, paths), paths=paths)
        spec_states = (labels.SPEC, labels.SPEC_REVIEW, labels.SPEC_APPROVED)
        if stop:
            labels.transition(gh, number, issue.labels, remove=spec_states, add=(labels.SPEC_REVIEW,))
            gh.comment(number, f"{labels.SPEC_PR_PREFIX} {spec_dir} - PR #{pr} (size {size.size}: {'; '.join(reasons)}). Read spec.md, comment on the PR, then add `{labels.SPEC_APPROVED}` to continue with plan, tasks and analysis.")
            published = True
            return SpecResult("review", number, title, size.size, pr, spec_dir, reasons=reasons)
        if problems:
            labels.transition(gh, number, issue.labels, remove=spec_states, add=(labels.HUMAN,))
            reason = f"spec still has blocking findings after one fix pass (PR #{pr}): " + " | ".join(problems)
            gh.comment(number, f"Needs a maintainer: {reason}")
            published = True
            return SpecResult("human", number, title, size.size, pr, spec_dir, reason=reason)
        plan_size, size_label = ("s", labels.SIZE_S) if size.size == "s" else ("m", labels.SIZE_M)
        labels.transition(gh, number, issue.labels, remove=spec_states, add=(labels.PROPOSED, size_label))
        gh.comment(number, _plan_comment(kind, plan_size, spec_dir, pr, analysis))
        if auto := (size.size == "s" and not continuing):
            labels.transition(gh, number, (set(issue.labels) - set(spec_states)) | {labels.PROPOSED, size_label}, add=(labels.APPROVED,))
        published = True
        return SpecResult("ready", number, title, size.size, pr, spec_dir, auto=auto, reasons=reasons)
    finally:
        if not published:
            logger.warning("spec draft for #%s failed; spec worktree retained at %s for resume", number, worktree)
        else:
            _shared.rm_worktree(git, repo_root, worktree, managed_root=WORKTREE_ROOT)
