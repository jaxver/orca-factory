from datetime import datetime, timedelta, timezone

from factory_fakes import FakeGitHub

from orca_factory import labels, tick
from orca_factory.github import PullRequest


def _gh(failing: bool, repairing: bool = False):
    gh = FakeGitHub()
    gh.seed(8, "built", [])
    gh.prs["factory/issue-8"] = PullRequest(808, "factory/issue-8", checks_failing=failing)
    if repairing:
        gh.running_repairs.add("factory/issue-8")
    return gh


def test_red_pr_with_idle_repair_loop_is_flagged_and_digested():
    gh = _gh(failing=True)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert gh.labels(8) == {labels.HUMAN}
    assert report.stalled == [(8, "built")]
    assert "#8 built" in tick.format_digest(report)[1]


def test_red_pr_with_repair_in_progress_is_untouched():
    gh = _gh(failing=True, repairing=True)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert labels.HUMAN not in gh.labels(8) and report.stalled == []


def test_green_pr_is_untouched():
    gh = _gh(failing=False)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert labels.HUMAN not in gh.labels(8) and report.stalled == []


def test_already_flagged_item_is_not_reflagged_every_cycle():
    gh = _gh(failing=True)
    gh.add_labels(8, labels.HUMAN)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert report.stalled == [] and gh.comments == []


def test_sweep_failure_does_not_abort_the_cycle_and_is_reported():
    class BrokenSweep(FakeGitHub):
        def list_factory_prs(self):
            raise RuntimeError("Resource not accessible by personal access token")

    gh = BrokenSweep()
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert report.failures == [(0, "stalled-PR sweep", "Resource not accessible by personal access token")]
    assert "stalled-PR sweep" in tick.format_digest(report)[1]


def _gh_lanes_missing(created_at: str):
    gh = FakeGitHub()
    gh.seed(8, "built", [])
    gh.prs["factory/issue-8"] = PullRequest(
        808, "factory/issue-8", checks_failing=False, created_at=created_at, lanes_missing=True
    )
    return gh


def test_pr_whose_lanes_never_started_is_flagged_after_a_day():
    opened = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
    gh = _gh_lanes_missing(opened)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert gh.labels(8) == {labels.HUMAN}
    assert report.stalled == [(8, "built")]
    assert "never started" in gh.issue_comments(8)[0]


def test_fresh_pr_with_no_runs_yet_is_left_alone():
    opened = datetime.now(timezone.utc).isoformat()
    gh = _gh_lanes_missing(opened)
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None)
    assert labels.HUMAN not in gh.labels(8) and report.stalled == []
