from factory_fakes import FakeGitHub

from orca_factory import labels, tick


def _run(gh, implemented):
    def implement(issue):
        implemented.append(issue.number)
        return 900 + issue.number

    return tick.run_cycle(gh, classify_fn=None, implement_fn=implement)


def test_unapproved_plan_is_never_implemented():
    gh = FakeGitHub()
    gh.seed(1, "waiting", [labels.PROPOSED, labels.SIZE_S])
    implemented = []
    _run(gh, implemented)
    assert implemented == []
    assert gh.labels(1) == {labels.PROPOSED, labels.SIZE_S}


def test_approved_plan_is_implemented_and_state_cleared():
    gh = FakeGitHub()
    gh.seed(2, "go", [labels.PROPOSED, labels.APPROVED, labels.SIZE_S])
    implemented = []
    report = _run(gh, implemented)
    assert implemented == [2]
    assert report.opened == [(2, "go", 902)]
    assert gh.labels(2) == {labels.SIZE_S}


def test_approval_without_plan_proposed_is_not_second_guessed():
    """plan:approved alone is an approval (the swap-drops-approval trap): the tick builds it."""
    gh = FakeGitHub()
    gh.seed(3, "approved by swap", [labels.APPROVED])
    implemented = []
    report = _run(gh, implemented)
    assert implemented == [3]
    assert gh.labels(3) == set()
    assert report.failures == []


def test_approval_removed_before_cycle_means_no_implementation():
    gh = FakeGitHub()
    gh.seed(4, "cancelled", [labels.PROPOSED, labels.APPROVED])
    gh.remove_labels(4, labels.APPROVED)
    implemented = []
    _run(gh, implemented)
    assert implemented == []
