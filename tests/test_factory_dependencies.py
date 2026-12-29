import json

import pytest
from factory_fakes import FakeGitHub

from orca_factory import github, labels, tick
from orca_factory.classify import ClassifyResult

pytestmark = pytest.mark.usefixtures("no_live_reaper")


def _classify_ok(gh):
    def classify(issue):
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED, labels.SIZE_S)
        return ClassifyResult("plan", issue.number, issue.title)

    return classify


class CountingFakeGitHub(FakeGitHub):
    def __init__(self):
        super().__init__()
        self.open_checks: list[int] = []

    def is_issue_open(self, number: int) -> bool:
        self.open_checks.append(number)
        return super().is_issue_open(number)


@pytest.mark.parametrize(
    ("body", "self_number", "expected"),
    [
        ("Depends on #1", None, [1]),
        ("**Depends on #1.**", None, [1]),
        ("Blocked by #1, #2", None, [1, 2]),
        ("**Dependencies:** #1", None, [1]),
        ("- Depends on #1", None, [1]),
        ("* Blocked by #3", None, [3]),
        ("Depends on #1 and #2", None, [1, 2]),
        ("  - **Dependencies:** #4, #5", None, [4, 5]),
        ("**Depends on**: #6", None, [6]),
        ("Dependencies are tracked in #123", None, []),
        ("Dependencies #7", None, []),
        ("Split from #1", None, []),
        ("Origin: split-from #1", None, []),
        ("Closes #1", None, []),
        ("Depends on #5 and #6", 5, [6]),
        ("Depends on #2, #1, #2", None, [2, 1]),
        ("Depends on #1\nBlocked by #1, #3\nSplit from #9", None, [1, 3]),
        ("", None, []),
    ],
)
def test_dependency_numbers_parsing(body, self_number, expected):
    assert tick.dependency_numbers(body, self_number=self_number) == expected


def test_eligible_and_classify_skip_blocked_issues_without_consuming_cap():
    gh = FakeGitHub()
    gh.seed(1, "prereq", [labels.PROPOSED])
    gh.seed(2, "blocked", [labels.QUEUED], created="2026-01-01T00:00:01Z", body="Depends on #1")
    gh.seed(3, "free a", [labels.QUEUED], created="2026-01-01T00:00:02Z")
    gh.seed(4, "free b", [labels.QUEUED], created="2026-01-01T00:00:03Z")

    eligible = tick._eligible(gh, labels.QUEUED, 2, lambda n: False)
    assert [i.number for i in eligible] == [3, 4]

    dry_report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, dry_run=True, classify_cap=2)
    assert [n for n, _ in dry_report.planned_classify] == [3, 4]

    report = tick.run_cycle(gh, classify_fn=_classify_ok(gh), implement_fn=None, classify_cap=2)
    assert [n for n, _ in report.plans] == [3, 4]
    assert gh.labels(2) == {labels.QUEUED}


def test_closing_dependency_makes_issue_eligible_without_relabeling():
    gh = FakeGitHub()
    gh.seed(1, "prereq", [])
    gh.seed(2, "dependent", [labels.QUEUED], body="**Depends on #1.**")

    assert tick._eligible(gh, labels.QUEUED, 5, lambda n: False) == []

    gh.issues[1]["state"] = "CLOSED"
    assert [i.number for i in tick._eligible(gh, labels.QUEUED, 5, lambda n: False)] == [2]


def test_multi_dependency_stays_blocked_until_all_closed():
    gh = FakeGitHub()
    gh.seed(1, "p1", [], closed=True)
    gh.seed(2, "p2", [], closed=False)
    gh.seed(3, "dependent", [labels.QUEUED], body="Blocked by #1, #2")

    assert tick._eligible(gh, labels.QUEUED, 5, lambda n: False) == []

    gh.issues[2]["state"] = "CLOSED"
    assert [i.number for i in tick._eligible(gh, labels.QUEUED, 5, lambda n: False)] == [3]


def test_gh_error_fails_closed_for_dependent_without_blocking_others():
    class ErroringGitHub(FakeGitHub):
        def is_issue_open(self, number: int) -> bool:
            if number == 1:
                raise github.GhError("rate limited")
            return super().is_issue_open(number)

    gh = ErroringGitHub()
    gh.seed(1, "p1", [], closed=True)
    gh.seed(2, "dependent", [labels.QUEUED], body="Depends on #1")
    gh.seed(3, "independent", [labels.QUEUED])

    report = tick.run_cycle(gh, classify_fn=_classify_ok(gh), implement_fn=None, classify_cap=5)
    assert [n for n, _ in report.plans] == [3]
    assert gh.labels(2) == {labels.QUEUED}


def test_state_cache_avoids_duplicate_is_issue_open_calls():
    gh = CountingFakeGitHub()
    gh.seed(1, "shared prereq", [], closed=False)
    gh.seed(2, "dep a", [labels.QUEUED], body="Depends on #1")
    gh.seed(3, "dep b", [labels.QUEUED], body="Blocked by #1")
    gh.seed(4, "normal", [labels.QUEUED], body="Closes #1")

    eligible = tick._eligible(gh, labels.QUEUED, 5, lambda n: False)
    assert [i.number for i in eligible] == [4]
    assert gh.open_checks == [1]


def test_eligible_stops_dependency_lookups_once_cap_reached():
    gh = CountingFakeGitHub()
    gh.seed(1, "prereq", [], closed=False)
    gh.seed(2, "free", [labels.QUEUED], created="2026-01-01T00:00:01Z")
    gh.seed(3, "blocked", [labels.QUEUED], created="2026-01-01T00:00:02Z", body="Depends on #1")

    eligible = tick._eligible(gh, labels.QUEUED, 1, lambda n: False)
    assert [i.number for i in eligible] == [2]
    assert gh.open_checks == []


def test_github_is_issue_open_returns_state_boolean():
    calls = []

    def make_runner(state):
        def runner(args, input_text=None):
            calls.append(list(args))
            return json.dumps({"state": state})

        return runner

    assert github.GitHub(make_runner("OPEN")).is_issue_open(42) is True
    assert github.GitHub(make_runner("CLOSED")).is_issue_open(42) is False
    assert calls == [
        ["issue", "view", "42", "--json", "state"],
        ["issue", "view", "42", "--json", "state"],
    ]
