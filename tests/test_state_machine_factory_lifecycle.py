from __future__ import annotations

import ast
from pathlib import Path

import pytest
from factory_fakes import FakeGitHub

from orca_factory import labels, tick
from orca_factory.state_machine_graph import find_violations

REPO_ROOT = Path(__file__).resolve().parents[1]
FACTORY_DIR = REPO_ROOT / "src" / "orca_factory"

NONE_STATE = "<none>"
ALL_STATES = [
    NONE_STATE,
    labels.QUEUED,
    labels.PROPOSED,
    labels.APPROVED,
    labels.REVISE,
    labels.SPEC,
    labels.SPEC_REVIEW,
    labels.SPEC_APPROVED,
    labels.REJECTED,
    labels.HUMAN,
]


def _edges_for(actors: tuple[str, ...]) -> dict[str, set[str]]:
    edges: dict[str, set[str]] = {state: set() for state in ALL_STATES}
    for actor in actors:
        table = labels.ISSUE_STATE_TRANSITIONS[actor]
        for src, dsts in table.items():
            src_key = NONE_STATE if src is None else src
            for dst in dsts:
                dst_key = NONE_STATE if dst is None else dst
                if dst_key != src_key:
                    edges[src_key].add(dst_key)
    return edges


def test_combined_issue_lifecycle_graph_is_sound():
    edges = _edges_for((labels.AUTOMATION, labels.HUMAN_ACTOR))
    violations = find_violations(
        edges,
        states=ALL_STATES,
        initial=[NONE_STATE],
        terminal=[],
        rest=[NONE_STATE, labels.HUMAN, labels.REJECTED],
    )
    assert violations == []


def test_automation_issue_lifecycle_graph_is_sound():
    edges = _edges_for((labels.AUTOMATION,))
    violations = find_violations(
        edges,
        states=ALL_STATES,
        initial=[NONE_STATE, labels.QUEUED, labels.SPEC_APPROVED, labels.REVISE],
        terminal=[labels.REJECTED, labels.HUMAN],
        rest=[NONE_STATE, labels.PROPOSED, labels.SPEC_REVIEW],
    )
    assert violations == []


def test_every_issue_state_label_write_goes_through_labels_transition():
    allowed_files = {"labels.py", "github.py"}
    allowed_non_state = {
        ("distress.py", "add_labels"),
        ("tick.py", "add_labels"),
    }
    direct_calls: list[tuple[str, int, str]] = []
    for path in sorted(FACTORY_DIR.glob("*.py")):
        if path.name in allowed_files:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Attribute) and func.attr in ("add_labels", "remove_labels")):
                continue
            if (path.name, func.attr) in allowed_non_state:
                first_arg = ast.unparse(node.args[0]) if node.args else ""
                second_arg = ast.unparse(node.args[1]) if len(node.args) > 1 else ""
                if (path.name == "distress.py" and second_arg == "labels.AGENT_REPORTED") or (
                    path.name == "tick.py" and first_arg == "pr" and second_arg == "labels.HOLD"
                ):
                    continue
            direct_calls.append((path.name, node.lineno, func.attr))
    assert direct_calls == []


def test_illegal_transition_raises_before_any_github_write():
    gh = FakeGitHub()
    gh.seed(1, "parked", [labels.HUMAN])
    with pytest.raises(labels.LabelError):
        labels.transition(gh, 1, gh.labels(1), remove=(labels.HUMAN,), add=(labels.QUEUED,))
    assert gh.labels(1) == {labels.HUMAN}


def test_park_clears_revise_alongside_proposed():
    gh = FakeGitHub()
    gh.seed(1, "revising", [labels.PROPOSED, labels.APPROVED, labels.REVISE, labels.WIP])
    report = tick.CycleReport()
    tick._park(gh, gh.issue(1), "boom", report)
    assert gh.labels(1) == {labels.HUMAN}
    labels.validate_labels(gh.labels(1))


def test_revision_landing_in_claim_window_aborts_build_and_releases_wip():
    gh = FakeGitHub()
    gh.seed(1, "race", [labels.PROPOSED, labels.APPROVED])
    built = []

    class RacingGitHub(FakeGitHub):
        def add_labels(self, number: int, *lbls: str) -> None:
            super().add_labels(number, *lbls)
            if number == 1 and labels.WIP in lbls:
                super().add_labels(number, labels.REVISE)

    rgh = RacingGitHub()
    rgh.seed(1, "race", [labels.PROPOSED, labels.APPROVED])
    tick.run_cycle(rgh, classify_fn=None, implement_fn=lambda issue: built.append(issue.number) or 101)
    assert built == []
    assert labels.WIP not in rgh.labels(1)
    assert labels.REVISE in rgh.labels(1)


def test_a_revision_that_lands_during_the_build_leaves_a_valid_label_set():
    gh = FakeGitHub()
    gh.seed(1, "race during build", [labels.PROPOSED, labels.APPROVED])

    def implement(issue):
        gh.add_labels(issue.number, labels.REVISE)
        return 501, True

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement)
    assert report.opened == [(1, "race during build", 501)]
    labels.validate_labels(gh.labels(1))
    assert gh.labels(1) == set()

