"""Label vocabulary: the state encoding shared by the tick, humans and the implement stage.

All issue state transitions must go through `transition()` backed by `ISSUE_STATE_TRANSITIONS`.
"""

from __future__ import annotations

import re

QUEUED = "triage:queued"
WIP = "triage:wip"
SIZE_S = "size:s"
SIZE_M = "size:m"
PROPOSED = "plan:proposed"
APPROVED = "plan:approved"
REVISE = "plan:revise"
REJECTED = "triage:rejected"
HUMAN = "triage:human"
AGENT_REPORTED = "agent-reported"
HOLD = "hold"
BATCH_QUEUED = "batch-queued"
BATCH_SAILED = "batch-sailed"
# Used by tick._stalled_sweep to skip PRs managed by batch workflows.
BATCH_MEMBER_LABELS = frozenset({BATCH_QUEUED, BATCH_SAILED})
SPEC_REVIEW = "spec:review"
SPEC_APPROVED = "spec:approved"
SPEC = "triage:spec"

STATE_LABELS = frozenset({QUEUED, PROPOSED, APPROVED, REVISE, REJECTED, HUMAN, SPEC, SPEC_REVIEW, SPEC_APPROVED})
SIZE_LABELS = frozenset({SIZE_S, SIZE_M})
ALL_LABELS = STATE_LABELS | SIZE_LABELS | {WIP}

PLAN_COMMENT_PREFIX = "**Plan**"
CARRIED_PLAN_PREFIX = "Plan (carried over"
SPEC_PR_PREFIX = "**Spec draft**"
_SPEC_DIR = re.compile(r"specs/\d{3}-[a-z0-9-]+")
_SPEC_PLAN = re.compile(r"^\*\*Plan\*\* \(kind: [^,)]+, size: [sm], spec: (specs/\d{3}-[a-z0-9-]+)\)")
SPEC_COMMENT_PREFIX = "**Spec brief**"

LABEL_COLORS = {
    QUEUED: "ededed",
    WIP: "fbca04",
    SIZE_S: "0e8a16",
    SIZE_M: "0e8a16",
    PROPOSED: "1d76db",
    APPROVED: "1d76db",
    REVISE: "1d76db",
    REJECTED: "d93f0b",
    HUMAN: "e99695",
    SPEC: "5319e7",
    SPEC_REVIEW: "5319e7",
    SPEC_APPROVED: "5319e7",
    AGENT_REPORTED: "c5def5",
}


class LabelError(ValueError):
    """Raised when an issue's labels violate the vocabulary rules."""


def validate_labels(labels) -> None:
    """At most one state label; `plan:proposed` is the base that `plan:approved` and `plan:revise` sit on."""
    states = STATE_LABELS & set(labels)
    on_plan = states & {APPROVED, REVISE, SPEC_APPROVED}
    if states & {APPROVED, REVISE} and PROPOSED not in states:
        raise LabelError(f"{sorted(states & {APPROVED, REVISE})} requires {PROPOSED}")
    if SPEC_APPROVED in states and SPEC_REVIEW not in states:
        raise LabelError(f"{SPEC_APPROVED} requires {SPEC_REVIEW}")
    if len(states - on_plan) > 1:
        raise LabelError(f"conflicting state labels: {sorted(states)}")


def state_of(labels) -> str | None:
    """Effective state: a pending revision outranks an approval (the approved plan is about to change)."""
    states = STATE_LABELS & set(labels)
    for top in (REVISE, APPROVED):
        if top in states and PROPOSED in states:
            return top
    if SPEC_APPROVED in states and SPEC_REVIEW in states:
        return SPEC_APPROVED
    return next(iter(states)) if len(states) == 1 else None


def spec_dir_of(comment: str) -> str | None:
    """Spec directory a spec-backed plan comment builds from (`**Plan** (kind: K, size: S, spec: specs/NNN-x)`)."""
    match = _SPEC_PLAN.match(comment)
    return match.group(1) if match else None


def spec_dir_in_draft(comment: str) -> str | None:
    """Spec directory named in a `**Spec draft**` comment (the spec stage resumes from it)."""
    if not comment.startswith(SPEC_PR_PREFIX):
        return None
    match = _SPEC_DIR.search(comment)
    return match.group(0) if match else None


AUTOMATION = "automation"
HUMAN_ACTOR = "human"

_S = frozenset
ISSUE_STATE_TRANSITIONS: dict[str, dict[str | None, frozenset]] = {
    AUTOMATION: {
        None: _S({HUMAN}),
        QUEUED: _S({PROPOSED, SPEC, REJECTED, HUMAN}),
        PROPOSED: _S({APPROVED, HUMAN}),
        APPROVED: _S({None, HUMAN}),
        REVISE: _S({PROPOSED, REJECTED, SPEC, HUMAN}),
        SPEC: _S({SPEC_REVIEW, PROPOSED, HUMAN}),
        SPEC_REVIEW: _S({HUMAN}),
        SPEC_APPROVED: _S({SPEC_REVIEW, PROPOSED, HUMAN}),
        REJECTED: _S(),
        HUMAN: _S(),
    },
    HUMAN_ACTOR: {
        None: _S({QUEUED}),
        HUMAN: _S({QUEUED, None}),
        REJECTED: _S({QUEUED}),
        QUEUED: _S(),
        PROPOSED: _S({APPROVED, REVISE}),
        APPROVED: _S({REVISE}),
        REVISE: _S({APPROVED}),
        SPEC: _S(),
        SPEC_REVIEW: _S({SPEC_APPROVED}),
        SPEC_APPROVED: _S(),
    },
}


def check_edge(before, after, actor: str) -> None:
    """Raise LabelError unless `before` -> `after` is a valid label set and an edge `actor` may take."""
    after_set = set(after)
    if not (
        APPROVED in after_set
        and APPROVED in before
        and PROPOSED not in before
        and (STATE_LABELS & after_set) == {APPROVED}
    ):
        validate_labels(after_set)
    src, dst = state_of(before), state_of(after_set)
    if src != dst and dst not in ISSUE_STATE_TRANSITIONS[actor].get(src, frozenset()):
        raise LabelError(f"{actor} may not move the issue from {src} to {dst}")


def transition(gh, number: int, before, *, add=(), remove=(), actor: str = AUTOMATION) -> None:
    """The one writer: checks the edge against the table before the first API write, then applies it."""
    after = (set(before) - set(remove)) | set(add)
    check_edge(before, after, actor)
    if remove:
        gh.remove_labels(number, *remove)
    if add:
        gh.add_labels(number, *add)
