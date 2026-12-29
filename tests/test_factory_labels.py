from itertools import chain, combinations

import pytest

from orca_factory import labels


def test_vocabulary_matches_contract():
    assert {
        labels.QUEUED,
        labels.WIP,
        labels.SIZE_S,
        labels.SIZE_M,
        labels.PROPOSED,
        labels.APPROVED,
        labels.REJECTED,
        labels.HUMAN,
        labels.SPEC,
        labels.SPEC_REVIEW,
        labels.SPEC_APPROVED,
    } == {
        "triage:queued",
        "triage:wip",
        "size:s",
        "size:m",
        "plan:proposed",
        "plan:approved",
        "triage:rejected",
        "triage:human",
        "triage:spec",
        "spec:review",
        "spec:approved",
    }


@pytest.mark.parametrize(
    "combo",
    [
        {labels.QUEUED, labels.HUMAN},
        {labels.SPEC, labels.PROPOSED},
        {labels.SPEC, labels.QUEUED},
        {labels.SPEC_APPROVED},
        {labels.SPEC_REVIEW, labels.PROPOSED},
        {labels.PROPOSED, labels.REJECTED},
        {labels.APPROVED},
        {labels.QUEUED, labels.APPROVED},
    ],
)
def test_invalid_combinations_rejected(combo):
    with pytest.raises(labels.LabelError):
        labels.validate_labels(combo)


def test_effective_state_prefers_approval_when_plan_exists():
    assert labels.state_of({labels.PROPOSED, labels.APPROVED}) == labels.APPROVED
    assert labels.state_of({labels.PROPOSED, labels.WIP}) == labels.PROPOSED
    assert labels.state_of({"bug"}) is None


def test_revise_sits_on_a_proposed_plan_only():
    labels.validate_labels({labels.PROPOSED, labels.REVISE})
    labels.validate_labels({labels.PROPOSED, labels.APPROVED, labels.REVISE})
    for combo in ({labels.REVISE}, {labels.QUEUED, labels.REVISE}, {labels.PROPOSED, labels.REVISE, labels.HUMAN}):
        with pytest.raises(labels.LabelError):
            labels.validate_labels(combo)


def test_pending_revision_outranks_approval():
    assert labels.state_of({labels.PROPOSED, labels.APPROVED, labels.REVISE}) == labels.REVISE
    assert labels.state_of({labels.PROPOSED, labels.REVISE}) == labels.REVISE


def test_spec_approval_sits_on_the_spec_review_state_and_outranks_it():
    labels.validate_labels({labels.SPEC_REVIEW, labels.SPEC_APPROVED, labels.WIP})
    assert labels.state_of({labels.SPEC_REVIEW, labels.SPEC_APPROVED}) == labels.SPEC_APPROVED
    assert labels.state_of({labels.SPEC_REVIEW}) == labels.SPEC_REVIEW


def test_every_valid_label_set_has_one_effective_state_among_its_own_labels():
    """All 4096 subsets: a set the validator accepts always names its state, and only with a state label."""
    every = sorted(labels.ALL_LABELS)
    broken = []
    for combo in chain.from_iterable(combinations(every, size) for size in range(len(every) + 1)):
        chosen = set(combo)
        try:
            labels.validate_labels(chosen)
        except labels.LabelError:
            continue
        state = labels.state_of(chosen)
        has_state_label = bool(labels.STATE_LABELS & chosen)
        if (state is not None) != has_state_label or (state is not None and state not in chosen):
            broken.append((combo, state))
    assert broken == []


def test_agent_reported_label_is_named_and_has_a_sync_colour():
    assert labels.LABEL_COLORS["agent-reported"] == "c5def5"
    assert labels.state_of({"agent-reported"}) is None
