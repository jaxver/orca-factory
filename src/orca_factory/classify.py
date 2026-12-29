"""One triage run: dossier -> plan -> lint (one repair) -> stronger-model review that fixes the plan -> label."""

from __future__ import annotations

import functools
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from orca_factory import labels, split_manifest
from orca_factory import plan as planlib
from orca_factory.dossier import Dossier

logger, Runner = logging.getLogger(__name__), Callable[..., str]
PLAN_SKILL, REVIEW_SKILL = "skills/factory-plan/SKILL.md", "skills/factory-plan-review/SKILL.md"
_HARNESS_ROOT, _MARKER = Path(__file__).resolve().parents[2], re.compile(r"(?m)^\s*=== .+? ===\s*$")
REJECT_OUTCOMES, SPEC_OUTCOME, _MAX_FAILURE_DETAIL = ("reject", "rejected"), "spec", 6000

PROMPT = "You are triaging backlog issue #{number}: {title}\n\nFollow the skill below. The repository checkout is the code the plan will be built on; it is read-only\nfor you. The dossier below was assembled from that checkout before you started; verify it, do not trust it blindly.\n\n=== SKILL ===\n{skill}\n=== END SKILL ===\n\n{body}\n\n=== DOSSIER ===\n{dossier}\n=== END DOSSIER ===\n\n{schema}\nUse outcome \"human\" when you cannot decide or the item needs a maintainer decision, \"rejected\" when it is not worth\ndoing (give the reason).\n"
REVISE_PROMPT = "You are revising the plan for backlog issue #{number}: {title}, because the maintainer asked for a change.\n\nFollow the skill below. Rebuild the plan against the current checkout (it may have moved since the plan was\nwritten) and against the maintainer's feedback. Keep what was right, change what the feedback or the code requires, and\nanswer with the COMPLETE new plan, not a diff.\n\n=== SKILL ===\n{skill}\n=== END SKILL ===\n\n{body}\n\n=== DOSSIER ===\n{dossier}\n=== END DOSSIER ===\n\n=== CURRENT PLAN (as posted) ===\n{current}\n=== END CURRENT PLAN ===\n\n=== MAINTAINER FEEDBACK (comments after the plan) ===\n{feedback}\n=== END FEEDBACK ===\n\n{schema}\nUse outcome \"human\" when the feedback needs a maintainer decision you cannot settle, \"rejected\" when the maintainer's\nfeedback or the evidence shows the item is not worth doing (give the reason).\n"
REPAIR_PROMPT = "Your plan for backlog issue #{number} failed the mechanical plan lint. Fix every item and answer again\nwith the complete corrected JSON object (same schema); do not explain, do not drop content that was fine.\n\nLint failures:\n{errors}\n\nYour previous answer:\n{previous}\n\n{schema}\n"
REVIEW_PROMPT = "You are the plan reviewer for backlog issue #{number}: {title}\n\nFollow the skill below. You may and should FIX the plan yourself: edit weak, wrong or missing items and\nreturn the complete corrected plan. Do not merely list findings. Escalate (outcome \"human\") only for a decision no\nrepository evidence can settle.\n\n=== SKILL ===\n{skill}\n=== END SKILL ===\n\n{body}\n\n=== DOSSIER ===\n{dossier}\n=== END DOSSIER ===\n\n{maintainer}=== VERDICT UNDER REVIEW (JSON: a plan, or a proposal to reject the issue) ===\n{plan}\n=== END VERDICT ===\n\n{schema}\nAdd one more top-level key to the JSON object:\n \"review\": {{\"verdict\": \"pass\" | \"fixed\" | \"human\", \"changes\": [\"one line per thing you changed and why\"],\n             \"reason\": \"required when verdict is human: the question for the maintainer, in one line\"}}\n"
MAINTAINER_BLOCK = "=== MAINTAINER FEEDBACK (binding: apply it exactly; do not undo it while fixing other things) ===\n{feedback}\n=== END FEEDBACK ===\n\n"
INVALID_JSON_PROMPT = "Your answer to the previous request for backlog issue #{number} did not contain a valid JSON\nobject, so nothing was used: {error}.\nAnswer again with ONLY the complete corrected JSON object. Escape every double quote inside a string value as \\\" (or\nuse single quotes inside the text), and do not put comments or trailing commas in it.\n\nYour previous answer:\n{previous}\n"

def skill_text(path: str) -> str:
    text = (_HARNESS_ROOT / path).read_text(encoding="utf-8")
    return text.split("---", 2)[-1].strip() if text.startswith("---") else text

@dataclass(frozen=True)
class ClassifyResult:
    outcome: str
    number: int
    title: str
    size: str | None = None
    reason: str | None = None
    review: str | None = None
    questions: int = 0

@dataclass(frozen=True)
class Revision:
    current: str
    feedback: str

def session_text(output: str) -> str:
    chunks = []
    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and event.get("type") == "text":
            chunks.append(str((event.get("part") or {}).get("text", "")))
    return "\n".join(chunks) if chunks else output

def revision_of(comments: list[str]) -> Revision:
    for i in range(len(comments) - 1, -1, -1):
        if comments[i].startswith((labels.PLAN_COMMENT_PREFIX, labels.CARRIED_PLAN_PREFIX)):
            return Revision(comments[i], "\n\n---\n\n".join(comments[i + 1 :]) or "(no comment: re-plan against the current checkout)")
    raise RuntimeError("no posted plan comment to revise")

def _json_problem(text: str) -> str | None:
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced[-1] if fenced else (text[s : e + 1] if (e := text.rfind("}")) > (s := text.find("{")) else text[s:] if s >= 0 else "")
    if not candidate:
        return None
    try:
        json.loads(candidate)
    except json.JSONDecodeError as exc:
        return f"{exc.msg} at line {exc.lineno} column {exc.colno}"
    return None

def _bare_plan(text: str, fallback: dict | None) -> dict | None:
    obj = planlib.last_json(text, "summary") if fallback is not None else None
    return {**fallback, "plan": obj} if obj is not None and "outcome" not in obj else None

def _final_json(text: str) -> dict | None:
    return planlib.last_json(text, "outcome")

def _ask(runner: Runner, prompt: str, cwd, number: int, fallback: dict | None = None) -> dict | None:
    text = session_text(runner(prompt, cwd, False))
    if (verdict := _final_json(text) or _bare_plan(text, fallback)) is not None or (problem := _json_problem(text)) is None:
        return verdict
    text = session_text(runner(INVALID_JSON_PROMPT.format(number=number, error=problem, previous=text[-12000:]), cwd, False))
    return _final_json(text) or _bare_plan(text, fallback)

def _to_human(gh, issue, reason: str, revising: bool = False) -> ClassifyResult:
    if revising:
        labels.transition(gh, issue.number, issue.labels, remove=(labels.REVISE, labels.APPROVED))
        gh.comment(issue.number, f"Plan revision did not produce a new plan, the existing plan stands ({labels.APPROVED} was cleared; re-approve it if you still want it built): {reason}")
    else:
        labels.transition(gh, issue.number, issue.labels, remove=(labels.QUEUED,), add=(labels.HUMAN,))
        gh.comment(issue.number, f"Needs a maintainer: {reason}")
    return ClassifyResult("human", issue.number, issue.title, reason=reason)

to_human = _to_human

def _problems(verdict: dict, dossier: Dossier, env: planlib.LintEnv) -> list[str]:
    if verdict.get("outcome") in REJECT_OUTCOMES:
        return [p] if (p := planlib.rejection_problem(verdict)) else []
    if verdict.get("outcome") == SPEC_OUTCOME:
        return [p] if (p := planlib.spec_problem(verdict)) else []
    return ([p] if (p := planlib.kind_problem(verdict)) else []) + planlib.lint(verdict.get("plan"), size=verdict["size"], env=env, must_cite=dossier.must_cite, perf=dossier.perf)

def _oversized(verdict: dict, dossier: Dossier) -> str | None:
    if (size := verdict.get("size")) not in ("s", "m"):
        return f"size {size!r} exceeds the s/m the factory may implement"
    return f"size {size!r} is below the issue's own Effort guess L; the factory builds s/m only, so split the issue or lower the guess" if dossier.effort == "l" else None

def _failure_detail(errors: list[str]) -> str:
    if len(joined := "; ".join(errors)) <= _MAX_FAILURE_DETAIL:
        return joined
    kept, used = [], 0
    for err in errors:
        used += len(err) + (2 if kept else 0)
        if used > _MAX_FAILURE_DETAIL:
            break
        kept.append(err)
    return "; ".join(kept) + f"; ... {len(errors) - len(kept)} more violations truncated"

def _lint_and_repair(runner: Runner, verdict: dict, dossier: Dossier, env: planlib.LintEnv, cwd, number: int, label: str, *, swallow_error: bool = False) -> tuple[dict, str | None]:
    if verdict.get("outcome") == "plan" and (reason := _oversized(verdict, dossier)) is not None:
        return verdict, reason
    if not (errors := _problems(verdict, dossier, env)):
        return verdict, None
    try:
        repaired = _ask(runner, REPAIR_PROMPT.format(number=number, errors="\n".join(f"- {e}" for e in errors), previous=json.dumps(verdict, indent=1), schema=planlib.SCHEMA_HELP), cwd, number, fallback=verdict)
    except Exception:
        if not swallow_error:
            raise
        logger.exception("review repair failed; keeping lint failure")
        repaired = None
    verdict = {**repaired, "review": verdict["review"]} if (repaired is not None and "review" in verdict) else (repaired or verdict)
    if verdict.get("outcome") == "plan":
        if (reason := _oversized(verdict, dossier)) is not None:
            return verdict, reason
        if errors := _problems(verdict, dossier, env):
            return verdict, f"{label} failed lint after one repair: " + _failure_detail(errors)
    return verdict, None

def classify_item(gh, issue, runner: Runner, cwd=None, *, reviewer: Runner | None = None, dossier_fn: Callable[[object], Dossier] | None = None, env: planlib.LintEnv | None = None, revision: Revision | None = None) -> ClassifyResult:
    revising, dossier, env = revision is not None, dossier_fn(issue) if dossier_fn else Dossier("(none)"), env or planlib.LintEnv()
    fail = functools.partial(_to_human, revising=revising)
    ctx = dict(number=issue.number, title=issue.title, body=_MARKER.sub("----", issue.body), dossier=dossier.text, schema=planlib.SCHEMA_HELP)
    first = PROMPT.format(skill=skill_text(PLAN_SKILL), **ctx) if revision is None else REVISE_PROMPT.format(skill=skill_text(PLAN_SKILL), current=revision.current, feedback=revision.feedback, **ctx)
    if (verdict := _ask(runner, first, cwd, issue.number)) is None:
        return fail(gh, issue, "classifier returned no usable verdict")
    if verdict.get("outcome") in ("plan", SPEC_OUTCOME, *REJECT_OUTCOMES):
        verdict, err = _lint_and_repair(runner, verdict, dossier, env, cwd, issue.number, "plan")
        if err is not None:
            return fail(gh, issue, err)
    review: dict | None = None
    if verdict.get("outcome") in ("plan", SPEC_OUTCOME, *REJECT_OUTCOMES) and reviewer is not None:
        maintainer = MAINTAINER_BLOCK.format(feedback=revision.feedback) if revision else ""
        try:
            reviewed = _ask(reviewer, REVIEW_PROMPT.format(skill=skill_text(REVIEW_SKILL), plan=json.dumps(verdict, indent=1), maintainer=maintainer, **ctx), cwd, issue.number)
        except Exception as exc:
            logger.exception("review model failed; planner verdict kept unreviewed")
            outage = str(exc).strip().splitlines()[0][:200] if str(exc).strip() else type(exc).__name__
            reviewed, review = None, {"verdict": "unavailable", "changes": [f"the review model failed ({outage}); the verdict is unreviewed"]}
        if reviewed is None and review is None:
            return fail(gh, issue, "plan reviewer returned no usable verdict")
        if reviewed is not None:
            draft_plan = verdict.get("plan") if verdict.get("outcome") == "plan" else None
            if not isinstance(review := reviewed.get("review"), dict):
                rewrote = reviewed.get("outcome") == "plan" and reviewed.get("plan") != draft_plan
                review = {"verdict": "fixed", "changes": ["the reviewer changed the verdict without recording what changed"]} if rewrote else {"verdict": "pass"}
            verdict = reviewed
        if verdict.get("outcome") == "plan":
            verdict, err = _lint_and_repair(reviewer, {**verdict, **({"review": reviewed.get("review")} if reviewed is not None else {})}, dossier, env, cwd, issue.number, "reviewed plan", swallow_error=True)
            if err is not None:
                return fail(gh, issue, err)
    return _apply(gh, issue, verdict, review, revising)

def _sibling_paths(gh, own_number: int) -> dict[int, list[str]]:
    found: dict[int, list[str]] = {}
    for other in gh.list_issues(labels.PROPOSED):
        if other.number != own_number:
            for body in reversed(gh.issue_comments(other.number)):
                if body.startswith(labels.PLAN_COMMENT_PREFIX):
                    if paths := planlib.comment_paths(body):
                        found[other.number] = paths
                    break
    return found

def _review_note(review: dict | None) -> str:
    if not review:
        return ""
    changes = [str(c) for c in review.get("changes") or []]
    return f"\n\nReview ({review.get('verdict') or 'pass'}): " + ("; ".join(changes) if changes else "confirmed, no changes")

def _apply(gh, issue, verdict: dict, review: dict | None, revising: bool = False) -> ClassifyResult:
    outcome, fail = verdict.get("outcome"), functools.partial(_to_human, revising=revising)
    stale = (labels.QUEUED, labels.REVISE, labels.APPROVED, labels.PROPOSED) if revising else (labels.QUEUED,)
    if outcome in REJECT_OUTCOMES:
        reason = str(verdict.get("reason") or "no reason given")
        if problem := planlib.rejection_problem(verdict):
            return fail(gh, issue, f"rejection has no allowed ground ({problem}); the agent said: {reason}")
        reason = f"[{verdict['ground']}] {reason}"
        labels.transition(gh, issue.number, issue.labels, remove=stale, add=(labels.REJECTED,))
        gh.comment(issue.number, f"Proposed rejection (maintainer confirms by closing): {reason}{_review_note(review)}")
        return ClassifyResult("rejected", issue.number, issue.title, reason=reason)
    if outcome == "human":
        if isinstance(raw_manifest := verdict.get("split_manifest"), dict):
            manifest, errors = split_manifest.validate_manifest(raw_manifest, kind=str(verdict.get("kind") or "feature"))
            if manifest is not None and manifest.auto_applicable:
                created = split_manifest.materialize_manifest(gh, issue, manifest)
                return fail(gh, issue, f"auto-split into {len(created)} queued slices: {', '.join(f'#{n}' for n in created.values())}")
            if manifest is not None:
                return fail(gh, issue, f"{str(verdict.get('reason') or 'classifier asked for a maintainer decision')}\n\n{split_manifest.render_split_proposal(manifest)}")
            if errors:
                return fail(gh, issue, f"{str(verdict.get('reason') or 'classifier asked for a maintainer decision')} (invalid split_manifest: {'; '.join(errors)})")
        return fail(gh, issue, str(verdict.get("reason") or "classifier asked for a maintainer decision"))
    if outcome not in ("plan", SPEC_OUTCOME):
        return fail(gh, issue, f"unrecognised outcome {outcome!r}")
    if review and review.get("verdict") == "human":
        return fail(gh, issue, str(review.get("reason") or verdict.get("reason") or "reviewer asked for a maintainer decision"))
    if outcome == SPEC_OUTCOME:
        if problem := planlib.spec_problem(verdict):
            return fail(gh, issue, f"spec route without a usable brief: {problem}")
        labels.transition(gh, issue.number, issue.labels, remove=(*stale, labels.SIZE_S, labels.SIZE_M), add=(labels.SPEC,))
        gh.comment(issue.number, planlib.render_spec_brief(verdict, review))
        return ClassifyResult("spec", issue.number, issue.title, reason=verdict["spec"]["why"], questions=len([q for q in verdict["spec"]["questions"] if str(q).strip()]))
    size = verdict["size"]
    size_remove = (labels.SIZE_M if size == "s" else labels.SIZE_S,) if revising else ()
    labels.transition(gh, issue.number, issue.labels, remove=(labels.QUEUED, labels.REVISE, labels.APPROVED, *size_remove), add=(labels.PROPOSED, labels.SIZE_S if size == "s" else labels.SIZE_M))
    paths = sorted({str(p) for e in verdict["plan"].get("files") or [] if isinstance(e, dict) and (p := e.get("path"))})
    gh.comment(issue.number, planlib.render_comment(verdict["plan"], str(verdict["kind"]), size, review, planlib.overlaps(paths, _sibling_paths(gh, issue.number))))
    return ClassifyResult("plan", issue.number, issue.title, size=size, review=(review or {}).get("verdict"))
