"""Daily cycle orchestrator: recovery sweep -> classify -> implement -> stalled-PR sweep -> digest."""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from orca_factory import (
    config,
    distress,
    github,
    labels,
    orca_pane,
    orca_workers,
    overlap_scheduler,
    pane,
    telemetry,
    worktree_reaper,
)
from orca_factory._agent_runner import EXEC_TOOLS, READ_ONLY_TOOLS, default_effort_for, resolve_model
from orca_factory.classify import session_text
from orca_factory.implement import BuildInFlight
from orca_factory.spec import SPEC_CALLS  # noqa: F401

CLASSIFY_CAP, IMPLEMENT_CAP, MAX_TRIES = 5, 3, 2
CLASSIFY_TIMEOUT_S, IMPLEMENT_TIMEOUT_S, STEER_TIMEOUT_S = 1800, 7200, 300
CLASSIFY_CALLS, SPEC_CAP, SPEC_TIMEOUT_S = 8, 1, CLASSIFY_TIMEOUT_S
LANES_STALE_AFTER = timedelta(hours=24)
FACTORY_AGENT_PREFIX, LIVE_AGENT_STATUSES = pane.AGENT_NAME_PREFIX, frozenset({"working", "blocked"})
FACTORY_ORCHESTRATOR = os.environ.get("FACTORY_ORCHESTRATOR", "orca").strip().lower()
logger, _claim_lock, INFRA_ERRORS = logging.getLogger(__name__), None, (github.GhError, RuntimeError)
REVIEW_MODEL_DEFAULT = "anthropic/claude-sonnet-5-6"
IMPLEMENT_MODEL_DEFAULT = "anthropic/claude-sonnet-5-6"
REVIEW_THINKING_DEFAULT, PLAN_THINKING_DEFAULT, CLASSIFY_THINKING_DEFAULT = "xhigh", "max", "high"
CHECK_TIMEOUT_S, CHECK_LANE_HOSTS = 3600, config.default_check_lane_hosts()
DIRECT_HARNESS_PROVIDERS = frozenset({"agy", "codex"})

@contextmanager
def _issue_claim(number: int):
    if _claim_lock is None:
        yield True
        return
    with _claim_lock(number) as mine:
        yield mine

class ProviderUnavailable(RuntimeError):
    """Model provider unreachable; outage, not a failure."""

@dataclass
class CycleReport:
    plans: list[tuple[int, str]] = field(default_factory=list)
    rejections: list[tuple[int, str, str]] = field(default_factory=list)
    specs: list[tuple[int, str, int]] = field(default_factory=list)
    failures: list[tuple[int, str, str]] = field(default_factory=list)
    stalled: list[tuple[int, str]] = field(default_factory=list)
    building: list[tuple[int, str]] = field(default_factory=list)
    opened: list[tuple[int, str, int]] = field(default_factory=list)
    recovered: list[int] = field(default_factory=list)
    planned_classify: list[tuple[int, str]] = field(default_factory=list)
    planned_implement: list[tuple[int, str]] = field(default_factory=list)
    planned_spec: list[tuple[int, str]] = field(default_factory=list)
    spec_prs: list[tuple[int, str, int | None, str]] = field(default_factory=list)
    provider_down: bool = False

def _lane_exit(issue, status: str, detail: str) -> None: print(f"[lane-exit] #{issue.number} {status}: {' '.join(str(detail).split())[:300]}", file=sys.stderr, flush=True)
def _banner(stage: str, issue) -> None: print(f"[{stage}] #{issue.number} {issue.title}", file=sys.stderr, flush=True)
def _attempt(fn: Callable, issue, tries: int):
    err: Exception | None = None
    for _ in range(tries):
        try: return fn(issue), None
        except (BuildInFlight, ProviderUnavailable) as exc: return None, exc
        except Exception as exc:
            logger.exception("session attempt failed for #%s", issue.number)
            err = exc
    return None, err

def _park(gh, issue, reason: str, report: CycleReport) -> None:
    labels.transition(
        gh,
        issue.number,
        issue.labels,
        remove=(
            labels.WIP,
            labels.QUEUED,
            labels.APPROVED,
            labels.PROPOSED,
            labels.REVISE,
            labels.SPEC,
            labels.SPEC_REVIEW,
            labels.SPEC_APPROVED,
        ),
        add=(labels.HUMAN,),
    )
    gh.comment(issue.number, f"Parked for a maintainer after {MAX_TRIES} failed tries: {reason}")
    report.failures.append((issue.number, issue.title, reason))

def _release_quietly(gh, issue) -> None:
    try: labels.transition(gh, issue.number, issue.labels, remove=(labels.WIP,))
    except INFRA_ERRORS: logger.exception("claim release failed for #%s", issue.number)

def _provider_outage(gh, issue, error: Exception, report: CycleReport) -> None:
    _release_quietly(gh, issue)
    report.provider_down = True
    report.failures.append((issue.number, issue.title, f"model provider unavailable, left in its queue: {error}"))

def _guarded(stage: str, report: CycleReport, fn: Callable, *args) -> None:
    try: fn(*args)
    except INFRA_ERRORS as exc:
        logger.exception("stage %s failed", stage)
        report.failures.append((0, stage, str(exc)))

def _recover(gh, is_live, report: CycleReport) -> None:
    for issue in gh.list_issues(labels.WIP):
        with _issue_claim(issue.number) as mine:
            if not mine:
                continue
            if is_live(issue.number):
                continue
            labels.transition(gh, issue.number, issue.labels, remove=(labels.WIP,))
            report.recovered.append(issue.number)

_DEP_LINE_RE = re.compile(
    r"^\s*(?:[-*]\s+)?(?:\*\*)?(?:(?:depends\s+on|blocked\s+by)(?:\*\*)?(?:\s*:)?|dependencies(?:\*\*)?\s*:)(?:\*\*)?(?=\s|#|$)",
    re.IGNORECASE,
)
_ISSUE_REF_RE = re.compile(r"(?<!\w)#(\d+)\b")

def dependency_numbers(body: str, *, self_number: int | None = None) -> list[int]:
    found: list[int] = []
    seen: set[int] = set()
    for line in (body or "").splitlines():
        if not _DEP_LINE_RE.match(line):
            continue
        for raw in _ISSUE_REF_RE.findall(line):
            num = int(raw)
            if num == self_number or num in seen:
                continue
            seen.add(num)
            found.append(num)
    return found

def _has_open_dependency(gh, issue, state_cache: dict[int, bool]) -> bool:
    deps = dependency_numbers(issue.body, self_number=issue.number)
    if not deps:
        return False
    is_open = getattr(gh, "is_issue_open", None)
    if not callable(is_open):
        return False
    for dep in deps:
        if dep not in state_cache:
            try:
                state_cache[dep] = bool(is_open(dep))
            except github.GhError as exc:
                logger.warning("dependency check failed for #%s -> #%s: %s", issue.number, dep, exc)
                state_cache[dep] = True
        if state_cache[dep]:
            return True
    return False

def _eligible(gh, label: str, cap: int, is_live, issue_filter: list[int] | None = None) -> list:
    issues = [i for i in gh.list_issues(label) if labels.WIP not in i.labels and not is_live(i.number)]
    if issue_filter is not None:
        by_n = {i.number: i for i in issues}
        issues = [by_n[n] for n in issue_filter if n in by_n]
    if label != labels.QUEUED:
        return issues[:cap]
    state_cache: dict[int, bool] = {}
    eligible: list = []
    for i in issues:
        if len(eligible) >= cap:
            break
        if not _has_open_dependency(gh, i, state_cache):
            eligible.append(i)
    return eligible

def _run_pool(items: list, fn: Callable, concurrency: int) -> None:
    if concurrency <= 1:
        for item in items: fn(item)
    else:
        with ThreadPoolExecutor(max_workers=concurrency) as pool: list(pool.map(fn, items))

def _claim_and_run(gh, issue, stage: str, fn, tries: int, report: CycleReport):
    labels.transition(gh, issue.number, issue.labels, add=(labels.WIP,))
    _banner(stage, issue)
    result, error = _attempt(fn, issue, tries)
    if isinstance(error, ProviderUnavailable):
        _provider_outage(gh, issue, error, report)
        return None
    if error is not None:
        _park(gh, issue, str(error), report)
        return None
    labels.transition(gh, issue.number, issue.labels, remove=(labels.WIP,))
    return result

def _iso_utc() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

_STAGE_MODELS: dict[str, str] = {}

def _emit_telemetry(issue_number: int, stage: str, outcome: str, wall_seconds: float, failure_class: str = "", human_touches: int = 0) -> None:
    model = _STAGE_MODELS.get(stage) or os.environ.get("FACTORY_MODEL", REVIEW_MODEL_DEFAULT)
    harness = model.split("/", 1)[0] if "/" in model else "pi"
    telemetry.record_event(
        telemetry.TelemetryEvent(
            timestamp=_iso_utc(),
            issue=issue_number,
            stage=stage,
            harness=harness,
            model=model,
            outcome=outcome,
            wall_seconds=round(max(0.0, wall_seconds), 3),
            failure_class=failure_class,
            human_touches=human_touches,
        ),
        best_effort=True,
    )

def _emit_implement_telemetry(issue_number: int, report: CycleReport, wall_seconds: float) -> None:
    if any(n == issue_number for n, *_ in report.building):
        return
    if any(n == issue_number for n, *_ in report.opened):
        _emit_telemetry(issue_number, "implement", "opened", wall_seconds)
    elif any(n == issue_number for n, *_ in report.failures):
        if report.provider_down:
            _emit_telemetry(issue_number, "implement", "provider_down", wall_seconds, failure_class="provider_unavailable")
        else:
            _emit_telemetry(issue_number, "implement", "parked", wall_seconds, failure_class="implement_failed", human_touches=1)

def _reap_worktrees(report: CycleReport) -> None:
    from orca_factory import implement
    reaped = worktree_reaper.reap_stale_worktrees(implement.WORKTREE_ROOT, github.REPO_ROOT)
    if reaped.errors:
        report.failures.append((0, "worktree reaper", "; ".join(reaped.errors)))

def _classify_stage(gh, classify_fn, is_live, dry_run, cap, tries, report: CycleReport, label: str = labels.QUEUED, concurrency: int = 1, issue_filter: list[int] | None = None) -> None:
    issues = _eligible(gh, label, cap, is_live, issue_filter)
    if dry_run:
        report.planned_classify.extend((i.number, i.title) for i in issues)
        return
    def claimed_one(issue) -> None:
        with _issue_claim(issue.number) as mine:
            if not mine or report.provider_down: return
            outage: list[ProviderUnavailable] = []
            def tracked(i):
                try: return classify_fn(i)
                except ProviderUnavailable as exc:
                    outage.append(exc)
                    raise
            started = datetime.now(timezone.utc)
            try:
                if (r := _claim_and_run(gh, issue, "classify", tracked, tries, report)) is None:
                    if not outage: shutil.rmtree(SESSIONS_ROOT / f"classify-{issue.number}", ignore_errors=True)
                    _emit_telemetry(issue.number, "classify", "provider_down" if outage else "parked", (datetime.now(timezone.utc) - started).total_seconds(), failure_class="provider_unavailable" if outage else "classify_failed", human_touches=0 if outage else 1)
                    return
                if r.outcome == "plan": report.plans.append((issue.number, issue.title + (f" [review: {r.review}]" if r.review else "")))
                elif r.outcome == "spec": report.specs.append((issue.number, issue.title, r.questions))
                elif r.outcome == "rejected": report.rejections.append((issue.number, issue.title, r.reason or ""))
                else: report.failures.append((issue.number, issue.title, r.reason or "needs a maintainer"))
                _emit_telemetry(issue.number, "classify", r.outcome, (datetime.now(timezone.utc) - started).total_seconds(), failure_class="" if r.outcome in ("plan", "spec") else r.outcome, human_touches=1 if r.outcome == "human" else 0)
            except INFRA_ERRORS as exc:
                logger.exception("gh infra failure on #%s", issue.number)
                _release_quietly(gh, issue)
                report.failures.append((issue.number, issue.title, str(exc)))
                _emit_telemetry(issue.number, "classify", "error", (datetime.now(timezone.utc) - started).total_seconds(), failure_class="infra_error", human_touches=1)
    _run_pool(issues, claimed_one, concurrency)

def _spec_state(r) -> str:
    return f"waiting for your read ({r.size}: {'; '.join(r.reasons)})" if r.outcome == "review" else ("ready; small, handed to the implement stage" if r.auto else "ready to dispatch (add plan:approved)")

def _spec_stage(gh, spec_fn, is_live, dry_run, cap, tries, report: CycleReport) -> None:
    for issue in (_eligible(gh, labels.SPEC_APPROVED, cap, is_live) + _eligible(gh, labels.SPEC, cap, is_live))[:cap]:
        if dry_run:
            report.planned_spec.append((issue.number, issue.title))
            continue
        if report.provider_down: return
        started = datetime.now(timezone.utc)
        try:
            if (r := _claim_and_run(gh, issue, "spec", spec_fn, tries, report)) is None:
                _emit_telemetry(issue.number, "spec", "provider_down" if report.provider_down else "parked", (datetime.now(timezone.utc) - started).total_seconds(), failure_class="provider_unavailable" if report.provider_down else "spec_failed", human_touches=0 if report.provider_down else 1)
                if report.provider_down: return
                continue
            if r.outcome == "human": report.failures.append((issue.number, issue.title, r.reason or "needs a maintainer"))
            else: report.spec_prs.append((issue.number, issue.title, r.pr, _spec_state(r)))
            _emit_telemetry(issue.number, "spec", r.outcome, (datetime.now(timezone.utc) - started).total_seconds(), failure_class="spec_human" if r.outcome == "human" else "", human_touches=1 if r.outcome == "human" else 0)
        except Exception as exc:
            logger.exception("cycle failed for #%s", issue.number)
            _release_quietly(gh, issue)
            report.failures.append((issue.number, issue.title, str(exc)))
            _emit_telemetry(issue.number, "spec", "error", (datetime.now(timezone.utc) - started).total_seconds(), failure_class="spec_exception", human_touches=1)

def revise_guard(gh, revise):
    from orca_factory import classify
    def run(issue):
        if labels.spec_dir_of(classify.revision_of(gh.issue_comments(issue.number)).current):
            return classify.to_human(gh, issue, f"this plan builds from a spec; change the spec in its spec PR (the plan only points at it), then re-add {labels.APPROVED}", revising=True)
        return revise(issue)
    return run

def _held(gh, dispatch_state, report: CycleReport) -> set[int]:
    claimed, entries = {i.number for i in gh.list_issues(labels.WIP)}, set(dispatch_state.dispatches())
    for number in entries - claimed:
        dispatch_state.forget(number)
    return entries & claimed

def _settle_stage(gh, implement_fn, held: set[int], tries, report: CycleReport, concurrency: int, issue_filter, dispatch_state) -> None:
    issues = [i for i in gh.list_issues(labels.WIP) if i.number in held and (issue_filter is None or i.number in issue_filter)]
    def one(issue) -> None:
        with dispatch_state.settling(issue.number) as sm, _issue_claim(issue.number) as cm:
            if sm and cm:
                _build_one(gh, issue, implement_fn, tries, report)
    _run_pool(issues, one, concurrency)

def _dispatch_plan(issues: list, *, mode: str, cap: int | None = None, concurrency: int = 1) -> None:
    numbers = " ".join(f"#{i.number}" for i in issues) or "(none)"
    detail = f"first wave <= {concurrency}: {numbers}" if cap is None else f"{numbers} (cap {cap}, concurrency {concurrency})"
    print(f"[plan] {mode} {f'{len(issues)} approved; ' if cap is None else f'{len(issues)}: '}{detail}", file=sys.stderr, flush=True)

def _select_implement_batch(gh, candidates: list, cap: int, concurrency: int) -> list:
    if concurrency <= 1 or len(candidates) <= 1:
        return candidates[:cap]
    in_flight_files = {i.number: overlap_scheduler.planned_files_for(gh, i.number) for i in gh.list_issues(labels.WIP)}
    candidate_files = {i.number: overlap_scheduler.planned_files_for(gh, i.number) for i in candidates}
    return overlap_scheduler.select_non_overlapping(candidates, in_flight_files=in_flight_files, candidate_files=candidate_files, cap=cap)

def _implement_stage(gh, implement_fn, is_live, dry_run, cap, tries, report: CycleReport, issue_filter=None, concurrency: int = 1) -> None:
    pool_candidates = _eligible(gh, labels.APPROVED, max(cap, cap * 2) if concurrency > 1 else cap, is_live, issue_filter)
    issues = _select_implement_batch(gh, pool_candidates, cap, concurrency)
    _dispatch_plan(issues, mode="build", cap=cap, concurrency=concurrency)
    def one(issue) -> None:
        started = datetime.now(timezone.utc)
        with _issue_claim(issue.number) as mine:
            if mine:
                _build_one(gh, issue, implement_fn, tries, report, dry_run)
                if not dry_run:
                    _emit_implement_telemetry(issue.number, report, (datetime.now(timezone.utc) - started).total_seconds())
        distress.flush_all(gh=gh)
    _run_pool(issues, one, 1 if dry_run else concurrency)

def _still_approved(lbls) -> bool:
    return labels.state_of(lbls) == labels.APPROVED

def _build_one(gh, issue, implement_fn, tries: int, report: CycleReport, dry_run: bool = False) -> None:
    """Claim, build, and settle one approved item. Never raises; records every outcome on the report.

    implement_fn returns (pr, converged) or a bare pr (converged). When converged is False, the PR
    gets the `hold` label and a comment naming the unmet criteria is posted on the issue, while
    WIP/APPROVED/PROPOSED/REVISE are cleared from the issue (no `triage:human` is added) and the PR
    is recorded on report.opened.
    """
    if labels.REVISE in issue.labels:
        return
    if dry_run:
        report.planned_implement.append((issue.number, issue.title))
        return
    if report.provider_down:
        return
    try:
        labels.transition(gh, issue.number, issue.labels, add=(labels.WIP,))
        fresh = gh.get_issue(issue.number)
        if not _still_approved(fresh.labels):
            labels.transition(gh, issue.number, fresh.labels, remove=(labels.WIP,))
            return
        _banner("implement", issue)
        outcome, error = _attempt(implement_fn, issue, tries)
        if isinstance(error, BuildInFlight):
            report.building.append((issue.number, issue.title))
            return
        if isinstance(error, ProviderUnavailable):
            _lane_exit(issue, "provider-down", str(error))
            _provider_outage(gh, issue, error, report)
            return
        if error is not None:
            _lane_exit(issue, "failed", str(error))
            _park(gh, issue, str(error), report)
            return
        pr, converged = outcome if isinstance(outcome, tuple) else (outcome, True)
        note = getattr(converged, "summary", "")
        if converged:
            _lane_exit(issue, "ok", f"PR #{pr} {note}".strip())
        else:
            gaps = [c.get("item") for c in (getattr(converged, "criteria", None) or ()) if c.get("status") != "met"]
            reason = (note + ("; unmet: " + ", ".join(gaps) if gaps else "")) if note else "plan convergence check did not run"
            gh.add_labels(pr, labels.HOLD)
            gh.comment(
                issue.number,
                f"PR #{pr} is held, not ready for review: the plan-completeness gate failed ({reason}).",
            )
            _lane_exit(issue, "held", f"PR #{pr} held: {reason}")
        labels.transition(
            gh, issue.number, fresh.labels, remove=(labels.WIP, labels.APPROVED, labels.PROPOSED, labels.REVISE)
        )
        report.opened.append((issue.number, issue.title, pr))
    except INFRA_ERRORS as exc:
        logger.exception("gh infra failure on #%s", issue.number)
        _release_quietly(gh, issue)
        report.failures.append((issue.number, issue.title, str(exc)))

def drain_approved(gh, implement_fn, *, concurrency: int, tries: int, is_live, report: CycleReport | None = None) -> CycleReport:
    report = report or CycleReport()
    in_flight, finished, queued = {}, set(), _eligible(gh, labels.APPROVED, 10**6, is_live)
    _dispatch_plan(queued, mode="drain", concurrency=concurrency)
    def claimed_build(issue) -> None:
        with _issue_claim(issue.number) as mine:
            if mine:
                _build_one(gh, issue, implement_fn, tries, report)
    def dispatch(pending: list) -> None:
        while pending and len(in_flight) < concurrency:
            issue = pending.pop(0)
            in_flight[issue.number] = pool.submit(claimed_build, issue)
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        dispatch(queued)
        while in_flight:
            done, _ = wait(list(in_flight.values()), return_when=FIRST_COMPLETED)
            for fut in done:
                num = next(n for n, f in in_flight.items() if f is fut)
                del in_flight[num]
                finished.add(num)
                fut.result()
            if not report.provider_down:
                dispatch([i for i in _eligible(gh, labels.APPROVED, 10**6, is_live) if i.number not in in_flight and i.number not in finished])
    return report

def _pr_is_old(created_at: str, now: datetime | None = None) -> bool:
    if not created_at: return False
    try: created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError: return True
    return (now or datetime.now(timezone.utc)) - (created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created) >= LANES_STALE_AFTER

def _stalled_sweep(gh, report: CycleReport) -> None:
    for pr in gh.list_factory_prs():
        if labels.BATCH_MEMBER_LABELS.intersection(pr.labels) or gh.repair_in_progress(pr.branch): continue
        stalled, missing = pr.checks_failing, pr.lanes_missing and _pr_is_old(pr.created_at)
        if not (stalled or missing): continue
        issue = gh.get_issue(number := int(pr.branch.removeprefix(github.FACTORY_BRANCH_PREFIX)))
        if labels.HUMAN in issue.labels: continue
        labels.transition(gh, number, issue.labels, remove=tuple(labels.STATE_LABELS - {labels.HUMAN}), add=(labels.HUMAN,))
        gh.comment(number, f"PR #{pr.number} is still failing its checks and the repair workflow has stopped." if stalled else f"PR #{pr.number} has no workflow runs on its head: the mandatory lanes never started.")
        report.stalled.append((number, issue.title))

def settle_dispatched(gh, implement_fn, dispatch_state, *, tries: int = 1, concurrency: int = 1, issue_filter: list[int] | None = None) -> CycleReport:
    report = CycleReport()
    _settle_stage(gh, implement_fn, _held(gh, dispatch_state, report), tries, report, concurrency, issue_filter, dispatch_state)
    return report

def run_cycle(
    gh, classify_fn, implement_fn, *, revise_fn=None, dry_run: bool = False,
    is_live: Callable[[int], bool] = lambda number: False, classify_cap: int = CLASSIFY_CAP,
    implement_cap: int = IMPLEMENT_CAP, spec_fn=None, spec_cap: int = SPEC_CAP, revise_cap: int | None = None,
    concurrency: int = 1, tries: int = MAX_TRIES, issue_filter: list[int] | None = None, dispatch_state=None,
) -> CycleReport:
    report, held = CycleReport(), set()
    if dispatch_state is not None and not dry_run:
        held, live = _held(gh, dispatch_state, report), is_live
        is_live = lambda number: number in held or live(number)  # noqa: E731
    if not dry_run:
        _guarded("worktree reaper", report, _reap_worktrees, report)
        _guarded("recovery sweep", report, _recover, gh, is_live, report)
    if revise_fn is not None or dry_run:
        _guarded("revise stage", report, _classify_stage, gh, revise_fn, is_live, dry_run, classify_cap if revise_cap is None else revise_cap, tries, report, labels.REVISE, concurrency)
    if classify_fn is not None or dry_run:
        _guarded("classify stage", report, _classify_stage, gh, classify_fn, is_live, dry_run, classify_cap, tries, report, labels.QUEUED, concurrency, issue_filter)
    if spec_fn is not None or dry_run:
        _guarded("spec stage", report, _spec_stage, gh, spec_fn, is_live, dry_run, spec_cap, tries, report)
    if held and implement_fn is not None:
        _guarded("settle stage", report, _settle_stage, gh, implement_fn, held, tries, report, concurrency, issue_filter, dispatch_state)
        implement_cap = max(0, implement_cap - len(report.building))
    _guarded("implement stage", report, _implement_stage, gh, implement_fn, is_live, dry_run, implement_cap, tries, report, issue_filter, concurrency)
    if not dry_run:
        _guarded("stalled-PR sweep", report, _stalled_sweep, gh, report)
    return report

def format_digest(report: CycleReport) -> tuple[str, str] | None:
    sections = [
        header + "\n" + "\n".join(fmt(i) for i in items)
        for attr, header, fmt in (
            ("plans", "Plans awaiting approval:", lambda x: f"- #{x[0]} {x[1]}"),
            ("specs", "Specs to write (needs the speckit flow before it can be planned):", lambda x: f"- #{x[0]} {x[1]} ({x[2]} open question{'s' if x[2] != 1 else ''})"),
            ("spec_prs", "Spec PRs (docs only; you merge them):", lambda x: f"- PR #{x[2]} for #{x[0]} {x[1]}: {x[3]}"),
            ("rejections", "Rejection proposals (close to confirm):", lambda x: f"- #{x[0]} {x[1]}: {x[2]}"),
        )
        if (items := getattr(report, attr))
    ]
    if attention := [f"- #{n} {t}: {r}" for n, t, r in report.failures] + [f"- #{n} {t}: PR red after repair loops stopped" for n, t in report.stalled]:
        sections.append("Needs you:\n" + "\n".join(attention))
    if report.opened:
        sections.append("PRs opened:\n" + "\n".join(f"- PR #{p} for #{n} {t}" for n, t, p in report.opened))
    if not sections:
        return None
    specs = f", {len(report.specs)} spec{'s' if len(report.specs) != 1 else ''} to write" if report.specs else ""
    return f"Factory: {len(report.plans)} plans ready{specs}, {len(report.failures) + len(report.stalled)} need you", "\n\n".join(sections)

def deliver(report: CycleReport, notify: Callable[[str, str], None]) -> bool:
    if (digest := format_digest(report)) is None:
        return False
    print(*digest, sep="\n")
    notify(*digest)
    return True

def herdr_notify(title: str, body: str) -> None:
    try:
        r = subprocess.run(["herdr", "notification", "show", title, "--body", body], capture_output=True, text=True, check=False, timeout=30)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"herdr notification timed out after {exc.timeout}s") from exc
    if r.returncode != 0:
        raise RuntimeError(f"herdr notification failed: {r.stderr.strip()[-400:]}")

def notification_log_path() -> Path:
    return Path(os.environ.get("FACTORY_NOTIFY_LOG", str(Path.home() / ".cache" / "factory" / "notifications.jsonl")))

def record_notification(title: str, body: str) -> None:
    """Durable local record: survives a missed monitor, a restart and a failed mail delivery."""
    path = notification_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(), "title": title, "body": body}) + "\n")
    except OSError as exc:
        print(f"[notify-failed] durable log {path}: {exc}", file=sys.stderr, flush=True)

def orca_mail_notify(title: str, body: str) -> None:
    """Wake the orchestrator through Orca orchestration mail (`FACTORY_NOTIFY_TO` = term_..., run:..., bot:..., etc.)."""
    recipient = os.environ.get("FACTORY_NOTIFY_TO", "").strip()
    if not recipient:
        raise RuntimeError("FACTORY_NOTIFY_TO is not set")
    try:
        result = subprocess.run(
            [orca_pane.ORCA_CLI, "orchestration", "send", "--to", recipient, "--type", "escalation", "--priority", "high", "--subject", title, "--body", body, "--json"],
            capture_output=True, text=True, check=False, timeout=30,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"orca notification timed out after {exc.timeout}s") from exc
    if result.returncode != 0:
        raise RuntimeError(f"orca notification failed: {result.stderr.strip()[-400:] or result.stdout.strip()[-400:]}")
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError:
        payload = {}
    if not isinstance(payload, dict):
        return
    if payload.get("ok") is False or "error" in payload:
        error = payload.get("error")
        detail = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(f"orca notification failed: {detail or payload}")

def orchestrator_notify(title: str, body: str) -> None:
    """Notify the orchestrator/owner: always stderr + durable log, then Orca mail, herdr fallback; never silent."""
    print(f"notify: {title}: {body}", file=sys.stderr, flush=True)
    record_notification(title, body)
    if FACTORY_ORCHESTRATOR == "herdr":
        herdr_notify(title, body)
        return
    recipient = os.environ.get("FACTORY_NOTIFY_TO", "").strip()
    delivered = False
    if recipient:
        try:
            orca_mail_notify(title, body)
            delivered = True
        except (RuntimeError, OSError) as exc:
            print(f"[notify-failed] orca mail to {recipient}: {exc}", file=sys.stderr, flush=True)
    if not delivered and shutil.which("herdr"):
        try:
            herdr_notify(title, body)
        except (RuntimeError, OSError) as exc:
            print(f"[notify-failed] herdr notification: {exc}", file=sys.stderr, flush=True)
    elif not delivered and not recipient:
        print("[notify-failed] no FACTORY_NOTIFY_TO and no herdr; event is in stderr and the durable log", file=sys.stderr, flush=True)

def provider_extensions(model: str) -> list[str]:
    if model.partition("/")[0] != "anthropic":
        return []
    raw = os.environ.get("FACTORY_ANTHROPIC_EXTENSION", "").strip()
    if not raw:
        return []
    if not (path := Path(raw).expanduser()).is_file():
        print(f"anthropic auth extension not found at {path}; Anthropic calls will be rejected", file=sys.stderr)
        return []
    return [str(path)]

SESSIONS_ROOT = Path.home() / ".cache" / "factory" / "sessions"
RESUME_NUDGE = "Continue this triage where the thread stopped: the issue, the dossier and the answer schema are already in your context. Do not restart the research. Output the final verdict JSON object now."


def resuming_runner(runner: Callable[..., str], sessions: Path) -> Callable[..., str]:
    """First call sends the continue nudge when a thread is already on disk, so a retry builds on it."""
    pending = any(sessions.glob("*.jsonl"))

    def run(prompt: str, cwd, write: bool) -> str:
        nonlocal pending
        if pending:
            pending = False
            prompt = RESUME_NUDGE
        return runner(prompt, cwd, write)

    return run


def _run_pi_command() -> list[str]:
    raw = os.environ.get("FACTORY_RUN_PI", "").strip()
    if not raw:
        raise FileNotFoundError(
            "FACTORY_RUN_PI is not configured; set it to the path of your run_pi.py script or runner executable"
        )
    path = Path(raw).expanduser()
    if not path.is_file():
        raise FileNotFoundError(f"FACTORY_RUN_PI points to missing file: {path}")
    return [sys.executable, str(path)] if path.suffix == ".py" else [str(path)]


def pi_runner(model: str, timeout_seconds: int = CLASSIFY_TIMEOUT_S, thinking: str | None = None, tools: str | None = None, extensions: tuple[str, ...] = (), env: dict[str, str] | None = None, session_dir: Path | None = None, worktree_sessions: bool = False, trusted_context: bool = False) -> Callable[..., str]:
    def run(prompt: str, cwd, write: bool, resume_prompt: str | None = None) -> str:
        directory = session_dir or (pane.sessions_dir(cwd or github.REPO_ROOT) if worktree_sessions else None)
        if directory is None:
            prompt_flags = ["--prompt", prompt]
        else:
            directory.mkdir(parents=True, exist_ok=True)
            continuing = any(directory.glob("*.jsonl")) and (resume_prompt is not None or not worktree_sessions)
            prompt_flags = ["--session-dir", str(directory), "--continue-prompt" if continuing else "--prompt", resume_prompt if continuing and resume_prompt is not None else prompt]
        cmd = [*_run_pi_command(), *prompt_flags, "--model", model, "--cwd", str(cwd or github.REPO_ROOT), "--timeout-seconds", str(timeout_seconds), "--resume-empty-final"]
        cmd += (["--write"] if write else []) + (["--thinking", thinking] if thinking else []) + (["--tools", tools] if tools else []) + (["--trusted-context"] if trusted_context else [])
        for ext in (*provider_extensions(model), *extensions): cmd.extend(["--extension", ext])
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=False, env={**github.sanitized_env(os.environ), **(env or {})}, timeout=timeout_seconds + 120)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"agent session timed out after {exc.timeout}s") from exc
        if result.returncode != 0:
            failure = f"agent session failed: {result.stderr.strip()[-400:]}"
            if "failure_category=connection_error" in result.stderr or "status=provider_error" in result.stderr: raise ProviderUnavailable(failure)
            raise RuntimeError(failure)
        shaped, text = f"{result.stdout}\n{result.stderr}".lower(), session_text(result.stdout)
        if "status=provider_error" in shaped or "pi provider " in shaped: raise ProviderUnavailable("agent session returned no final text (provider unavailable)")
        if not text: raise RuntimeError("agent session returned no final text")
        return text
    return run

def _is_live_factory_session_herdr(herdr=pane.herdr_json) -> Callable[[int], bool]:
    def predicate(number: int) -> bool:
        try: agents = herdr(["agent", "list"]).get("agents") or []
        except pane.HerdrError: return False
        issue_re = re.compile(rf"(?:^|[^0-9])factory-{number}(?:$|[^0-9])")
        for e in agents:
            if not isinstance(e, dict):
                continue
            info = e.get("agent") if isinstance(e.get("agent"), dict) else e
            name = str(info.get("name") or "")
            if not name.startswith(FACTORY_AGENT_PREFIX):
                continue
            if str(info.get("agent_status") or "") not in LIVE_AGENT_STATUSES:
                continue
            cwd = str(info.get("cwd") or "")
            if cwd.endswith("(deleted)") or not os.path.isdir(cwd):
                continue
            if issue_re.search(name) or issue_re.search(cwd):
                return True
        return False
    return predicate

def _is_live_factory_session_orca(orca=orca_pane.orca_json) -> Callable[[int], bool]:
    """Orca backend guard: a live agent terminal in issue N's lane (`<lane root>/factory-N`) outlives a
    killed tick (the orcad runtime owns the PTY), so the recovery sweep must not reset its branch.
    Agent terminals are the pi session (title carries the pi marker) and a dispatched worker (`worker-` title).
    The lane worktree's own untitled shell and any titled user shell are not sessions. A finished session
    (FACTORY-BUILD-DONE in its newest log) is not live either: the tick settles its completed worktree without
    starting a second agent.
    """
    root = str(orca_pane.ORCA_LANE_ROOT)
    def predicate(number: int) -> bool:
        try: terms = orca(["terminal", "list"]).get("terminals") or []
        except pane.HerdrError: return False
        lane = f"{root}{os.sep}factory-{number}"
        for term in terms:
            if not isinstance(term, dict):
                continue
            path = str(term.get("worktreePath") or term.get("worktreeId") or "").split("::", 1)[-1]
            if path != lane or not os.path.isdir(path):
                continue
            title = str(term.get("title") or "")
            if title.startswith("worker-"):
                return True
            if "\u03c0" not in title:
                continue
            if pane._session_complete(path):
                continue
            return True
        return False
    return predicate

def is_live_factory_session(herdr=pane.herdr_json, orca=orca_pane.orca_json) -> Callable[[int], bool]:
    return _is_live_factory_session_herdr(herdr) if FACTORY_ORCHESTRATOR == "herdr" else _is_live_factory_session_orca(orca)

def planning_runner(model: str, thinking: str | None = None, session_dir: Path | None = None) -> Callable[..., str]:
    ext = os.environ.get("FACTORY_AGENT_EXTENSION", "").strip()
    return pi_runner(model, thinking=thinking, tools=EXEC_TOOLS, extensions=((ext,) if ext else ()), session_dir=session_dir, trusted_context=True)

def checker_runner(model: str, thinking: str | None = None) -> Callable[..., str]:
    resolved = resolve_model(model) or model
    if resolved.partition("/")[0] in DIRECT_HARNESS_PROVIDERS:
        return pi_runner(resolved, timeout_seconds=CHECK_TIMEOUT_S, thinking=thinking, tools=EXEC_TOOLS)
    if not CHECK_LANE_HOSTS:
        return pi_runner(resolved, timeout_seconds=CHECK_TIMEOUT_S, thinking=thinking, tools=EXEC_TOOLS)
    ext_raw = os.environ.get("FACTORY_AGENT_TOOLS_EXTENSION", "").strip()
    ext = Path(ext_raw).expanduser() if ext_raw else None
    return pi_runner(
        resolved,
        timeout_seconds=CHECK_TIMEOUT_S,
        thinking=thinking,
        tools=f"{EXEC_TOOLS},win_lane",
        extensions=(str(ext),) if ext is not None and ext.is_file() else (),
        env={"PI_WIN_LANE_ALLOWED_HOSTS": CHECK_LANE_HOSTS},
    )

def implement_runner(model: str) -> Callable[..., str]:
    resolved = resolve_model(model) or model
    effort = default_effort_for(resolved, pane.THINKING)
    if resolved.partition("/")[0] in DIRECT_HARNESS_PROVIDERS:
        return pi_runner(resolved, timeout_seconds=IMPLEMENT_TIMEOUT_S, thinking=effort)
    model = resolved
    if FACTORY_ORCHESTRATOR == "herdr":
        visible = pane.pane_runner(model, notify=herdr_notify, timeout_s=IMPLEMENT_TIMEOUT_S)
    else:
        steward = pi_runner(os.environ.get("FACTORY_REVIEW_MODEL", REVIEW_MODEL_DEFAULT), timeout_seconds=STEER_TIMEOUT_S, thinking=CLASSIFY_THINKING_DEFAULT, tools=READ_ONLY_TOOLS)
        visible = orca_pane.pane_runner(model, notify=orchestrator_notify, timeout_s=IMPLEMENT_TIMEOUT_S, steward=steward, thinking=effort)
    headless = pi_runner(model, timeout_seconds=IMPLEMENT_TIMEOUT_S, thinking=effort, worktree_sessions=True)
    def run(prompt: str, cwd, write: bool, resume_prompt: str | None = None) -> str:
        resume = {"resume_prompt": resume_prompt} if resume_prompt is not None else {}
        try:
            return visible(prompt, cwd, write, **resume)
        except pane.HerdrError as exc:
            print(f"{FACTORY_ORCHESTRATOR} pane unavailable ({exc}); running headless", file=sys.stderr)
            return headless(prompt, cwd, write, **resume)
    return run

def _recent_workflow_runs(gh, workflow: str) -> list[dict]:
    try:
        return gh.workflow_runs(workflow)
    except github.GhError as exc:
        print(f"run lookup for {workflow} unavailable ({exc}); planning without CI evidence", file=sys.stderr)
        return []

@contextmanager
def planning_checkout(repo_root: Path):
    from orca_factory import implement
    try:
        implement.subprocess_git(["fetch", "origin", "main"], repo_root)
        implement.WORKTREE_ROOT.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix="factory-plan-", dir=implement.WORKTREE_ROOT))
        implement.subprocess_git(["worktree", "add", "--detach", str(tmp), "origin/main"], repo_root)
    except RuntimeError as exc:
        print(f"planning checkout unavailable ({exc}); planning against the lane checkout", file=sys.stderr)
        yield repo_root
        return
    try:
        yield tmp
    finally:
        try:
            implement.subprocess_git(["worktree", "remove", "--force", str(tmp)], repo_root)
        except RuntimeError:
            shutil.rmtree(tmp, ignore_errors=True)

def main(argv: list[str] | None = None) -> int:
    global _claim_lock
    previous, _claim_lock = _claim_lock, orca_workers.claim
    try:
        return _main(argv)
    finally:
        _claim_lock = previous

def _main(argv: list[str] | None) -> int:
    import fcntl
    import signal
    signal.signal(signal.SIGTERM, lambda _s, _f: sys.exit(143))
    from orca_factory import classify, dossier, implement, plan, spec
    p = argparse.ArgumentParser(description="Run one software-factory daily cycle.")
    for flag, kw in (
        ("--dry-run", dict(action="store_true")), ("--model", dict(default=os.environ.get("FACTORY_MODEL"))), ("--implement-model", dict(default=os.environ.get("FACTORY_IMPLEMENT_MODEL", IMPLEMENT_MODEL_DEFAULT))),
        ("--classify-thinking", dict(default=None)), ("--thinking", dict(default=None)), ("--review-model", dict(default=os.environ.get("FACTORY_REVIEW_MODEL", REVIEW_MODEL_DEFAULT))),
        ("--review-thinking", dict(default=None)), ("--classify-cap", dict(type=int, default=CLASSIFY_CAP)), ("--revise-cap", dict(type=int, default=None)),
        ("--concurrency", dict(type=int, default=2)), ("--spec-cap", dict(type=int, default=SPEC_CAP)), ("--implement-cap", dict(type=int, default=IMPLEMENT_CAP)),
        ("--issues", dict(type=str, default=None)), ("--implement-only", dict(action="store_true")), ("--drain", dict(action="store_true")),
        ("--settle", dict(action="store_true")), ("--lock", dict(type=Path, default=Path.home() / ".cache" / "factory" / "tick.lock")),
    ):
        p.add_argument(flag, **kw)
    args = p.parse_args(argv)
    args.model, args.implement_model, args.review_model = resolve_model(args.model), resolve_model(args.implement_model), resolve_model(args.review_model)
    classify_thinking = args.classify_thinking or os.environ.get("FACTORY_CLASSIFY_THINKING") or default_effort_for(args.model, CLASSIFY_THINKING_DEFAULT)
    plan_thinking = args.thinking or os.environ.get("FACTORY_THINKING") or default_effort_for(args.model, PLAN_THINKING_DEFAULT)
    review_thinking = args.review_thinking or os.environ.get("FACTORY_REVIEW_THINKING") or default_effort_for(args.review_model, REVIEW_THINKING_DEFAULT)
    if not args.model and not args.dry_run: p.error("--model (or FACTORY_MODEL) is required")
    _STAGE_MODELS.clear()
    _STAGE_MODELS.update({stage: model for stage, model in (
        ("classify", args.model), ("spec", args.implement_model), ("implement", args.model)) if model})
    if args.drain and args.dry_run: p.error("--drain builds live; --dry-run only lists the queue (use --implement-only --dry-run)")
    if args.settle and (args.drain or args.dry_run or os.environ.get("FACTORY_WORKERS") != "1"): p.error("--settle needs FACTORY_WORKERS=1 and cannot combine with --drain or --dry-run")
    try: gh = github.build_github()
    except github.MissingTokenError as exc:
        print(f"factory tick aborted: {exc}", file=sys.stderr)
        return 2
    args.lock.parent.mkdir(parents=True, exist_ok=True)
    with nullcontext() if args.settle else args.lock.open("w") as lock:
        if lock is not None:
            try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                print("another factory tick holds the lock; exiting", file=sys.stderr)
                return 0
            if not args.dry_run and FACTORY_ORCHESTRATOR == "orca": orca_pane.reap_orphan_sessions(keep=orca_workers.live_terminals(), notify=orchestrator_notify)
        with ExitStack() as stack:
            runner = reviewer = checker = None
            root = github.REPO_ROOT
            if not args.dry_run:
                classifier, runner = planning_runner(args.model, thinking=classify_thinking), pi_runner(args.model, thinking=plan_thinking)
                reviewer = pi_runner(args.review_model, thinking=review_thinking, tools=EXEC_TOOLS, trusted_context=True)
                spec_reviewer = pi_runner(args.review_model, thinking=review_thinking, tools=EXEC_TOOLS)
                checker = checker_runner(args.review_model, thinking=review_thinking)
                root = stack.enter_context(planning_checkout(github.REPO_ROOT))
                def triage(issue, revision=None):
                    sessions = SESSIONS_ROOT / f"classify-{issue.number}"
                    run = resuming_runner(planning_runner(args.model, thinking=classify_thinking, session_dir=sessions), sessions) if revision is None else classifier
                    result = classify.classify_item(gh, issue, run, root, reviewer=reviewer, dossier_fn=lambda i: dossier.build(i.title, i.body, root, workflow_runs=lambda n: _recent_workflow_runs(gh, n)), env=plan.LintEnv.for_repo(root), revision=revision)
                    if revision is None: shutil.rmtree(sessions, ignore_errors=True)
                    return result
            issue_filter = [int(x) for x in args.issues.split(",")] if args.issues else None
            only_build, workers = args.implement_only or args.drain, os.environ.get("FACTORY_WORKERS") == "1" and FACTORY_ORCHESTRATOR == "orca"
            if workers and args.drain: p.error("--drain waits for builds; with FACTORY_WORKERS=1 run the tick repeatedly instead")
            orca_worktrees = orca_pane.OrcaWorktrees(github.REPO_ROOT) if FACTORY_ORCHESTRATOR == "orca" else None
            def implement_one(issue):
                build, br, bsr = None, implement_runner(args.model), implement_runner(args.implement_model)
                direct_build = args.model.partition("/")[0] in DIRECT_HARNESS_PROVIDERS
                direct_spec = args.implement_model.partition("/")[0] in DIRECT_HARNESS_PROVIDERS
                if workers and not (direct_build and direct_spec):
                    build = orca_workers.IssueBuild(args.model, args.implement_model, issue.number, notify=orchestrator_notify)
                    if not direct_build:
                        br = build.run
                    if not direct_spec:
                        bsr = build.run_spec
                return implement.implement_item(gh, issue, br, implement.subprocess_git, github.REPO_ROOT, checker=checker, spec_runner=bsr, worktrees=orca_worktrees, build=build)
            if args.settle: report = settle_dispatched(gh, implement_one, orca_workers, tries=1, concurrency=args.concurrency, issue_filter=issue_filter)
            elif args.drain: report = drain_approved(gh, implement_one, concurrency=args.concurrency, tries=MAX_TRIES, is_live=is_live_factory_session())
            else:
                report = run_cycle(
                    gh, classify_fn=None if args.dry_run or only_build else triage, implement_fn=None if args.dry_run else implement_one,
                    spec_fn=None if args.dry_run or only_build else (lambda issue: spec.run_spec_item(gh, issue, runner, spec_reviewer, implement.subprocess_git, github.REPO_ROOT)),
                    revise_fn=None if args.dry_run or only_build else revise_guard(gh, lambda issue: triage(issue, classify.revision_of(gh.issue_comments(issue.number)))),
                    dry_run=args.dry_run, classify_cap=args.classify_cap, revise_cap=args.revise_cap, spec_cap=args.spec_cap, implement_cap=args.implement_cap,
                    concurrency=args.concurrency, tries=1 if workers else MAX_TRIES, is_live=(lambda n: False) if args.dry_run else is_live_factory_session(),
                    issue_filter=issue_filter, dispatch_state=orca_workers if workers else None,
                )
    if args.dry_run:
        print("classify:", report.planned_classify); print("spec:", report.planned_spec); print("implement:", report.planned_implement)
        return 0
    try: deliver(report, orchestrator_notify)
    except INFRA_ERRORS as exc:
        logger.exception("digest delivery failed")
        print(f"digest delivery failed: {exc}", file=sys.stderr)
        return 1
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
