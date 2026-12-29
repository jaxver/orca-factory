import re
from pathlib import Path

import pytest
from factory_fakes import FakeGitHub

from orca_factory import implement, labels, tick
from orca_factory.classify import ClassifyResult

pytestmark = pytest.mark.usefixtures("no_live_reaper")


def _classify_ok(gh):
    def classify(issue):
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED, labels.SIZE_S)
        return ClassifyResult("plan", issue.number, issue.title)

    return classify


def test_classify_stage_processes_at_most_five_oldest_first():
    gh = FakeGitHub()
    for n in range(1, 9):
        gh.seed(n, f"item {n}", [labels.QUEUED], created=f"2026-01-0{n}T00:00:00Z")
    report = tick.run_cycle(gh, classify_fn=_classify_ok(gh), implement_fn=None)
    assert [n for n, _ in report.plans] == [1, 2, 3, 4, 5]
    for n in (6, 7, 8):
        assert gh.labels(n) == {labels.QUEUED}


def test_dry_run_plans_without_writing():
    gh = FakeGitHub()
    for n in range(1, 8):
        gh.seed(n, f"item {n}", [labels.QUEUED], created=f"2026-01-0{n}T00:00:00Z")
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, dry_run=True)
    assert [n for n, _ in report.planned_classify] == [1, 2, 3, 4, 5]
    assert all(gh.labels(n) == {labels.QUEUED} for n in range(1, 8))


def test_implement_stage_runs_at_most_three_oldest_first():
    gh = FakeGitHub()
    for n in range(1, 7):
        gh.seed(n, f"item {n}", [labels.PROPOSED, labels.APPROVED], created=f"2026-01-0{n}T00:00:00Z")
    done = []

    def implement(issue):
        done.append(issue.number)
        return 700 + issue.number

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement)
    assert done == [1, 2, 3]
    assert [n for n, _, _ in report.opened] == [1, 2, 3]
    for n in (4, 5, 6):
        assert labels.APPROVED in gh.labels(n)


def test_failed_implementation_retried_once_then_parked_and_reported():
    gh = FakeGitHub()
    gh.seed(1, "flaky", [labels.PROPOSED, labels.APPROVED])
    attempts = []

    def implement(issue):
        attempts.append(issue.number)
        raise RuntimeError("session crashed")

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement)
    assert attempts == [1, 1]
    assert gh.labels(1) == {labels.HUMAN}
    assert not ({labels.WIP, labels.APPROVED, labels.PROPOSED} & gh.labels(1))
    assert report.failures == [(1, "flaky", "session crashed")]


def test_transient_failure_succeeds_on_second_try():
    gh = FakeGitHub()
    gh.seed(1, "transient", [labels.PROPOSED, labels.APPROVED])
    calls = []

    def implement(issue):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("blip")
        return 777

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement)
    assert len(calls) == 2 and report.opened == [(1, "transient", 777)] and not report.failures


def test_stage_infra_failure_is_recorded_and_the_cycle_continues():
    class FlakyClaim(FakeGitHub):
        def add_labels(self, number, *names):
            if labels.WIP in names and number == 1:
                raise RuntimeError("gh unavailable")
            super().add_labels(number, *names)

    gh = FlakyClaim()
    gh.seed(1, "item", [labels.QUEUED])
    gh.seed(2, "other", [labels.QUEUED])
    seen = []

    def classify(issue):
        seen.append(issue.number)
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED, labels.SIZE_S)
        return ClassifyResult("plan", issue.number, issue.title)

    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=None)
    assert seen == [2]
    assert [n for n, _, _ in report.failures] == [1]
    assert "gh unavailable" in report.failures[0][2]
    assert gh.labels(1) == {labels.QUEUED}
    assert "gh unavailable" in tick.format_digest(report)[1]


def test_gh_outage_fails_every_stage_visibly_without_raising():
    """The 02:00 tick ran with no `gh` on PATH: every stage failed in under a second. Each must be recorded with its
    cause so the digest (and the journal) can say so."""

    class Down(FakeGitHub):
        def list_issues(self, label):
            raise RuntimeError("[Errno 2] No such file or directory: 'gh'")

    report = tick.run_cycle(Down(), classify_fn=lambda i: None, implement_fn=lambda i: None, revise_fn=lambda i: None)
    stages = [title for _, title, _ in report.failures]
    for stage in ("recovery sweep", "revise stage", "classify stage", "implement stage"):
        assert stage in stages
    body = tick.format_digest(report)[1]
    assert "No such file or directory: 'gh'" in body and "classify stage" in body


def test_session_budgets_fit_the_systemd_unit_timeout():
    unit = Path(__file__).resolve().parents[1] / "ops" / "factory-daily.service"
    match = re.search(r"TimeoutStartSec=(\d+)", unit.read_text(encoding="utf-8"))
    assert match is not None
    worst_case = (
        2 * tick.CLASSIFY_CAP * tick.CLASSIFY_CALLS * tick.CLASSIFY_TIMEOUT_S
        + tick.SPEC_CAP * tick.SPEC_CALLS * tick.SPEC_TIMEOUT_S
        + tick.IMPLEMENT_CAP * tick.IMPLEMENT_TIMEOUT_S
    )
    assert int(match.group(1)) >= worst_case


def test_revision_runs_before_classify_and_blocks_implementation_until_redone():
    gh = FakeGitHub()
    gh.seed(1, "queued", [labels.QUEUED])
    gh.seed(2, "revise me", [labels.PROPOSED, labels.APPROVED, labels.REVISE])
    order, built = [], []

    def revise(issue):
        order.append(("revise", issue.number))
        gh.remove_labels(issue.number, labels.REVISE, labels.APPROVED)
        return ClassifyResult("plan", issue.number, issue.title)

    def classify(issue):
        order.append(("classify", issue.number))
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED)
        return ClassifyResult("plan", issue.number, issue.title)

    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=lambda i: built.append(i.number), revise_fn=revise)
    assert order == [("revise", 2), ("classify", 1)]
    assert built == [] and report.opened == []


def test_implement_skips_an_approved_issue_that_still_awaits_revision():
    gh = FakeGitHub()
    gh.seed(2, "x", [labels.PROPOSED, labels.APPROVED, labels.REVISE])
    built = []
    tick.run_cycle(gh, classify_fn=lambda i: None, implement_fn=lambda i: built.append(i.number), revise_fn=None)
    assert built == []



def test_provider_outage_leaves_the_item_queued_and_stops_every_stage():
    gh = FakeGitHub()
    gh.seed(1, "first", [labels.QUEUED])
    gh.seed(2, "second", [labels.QUEUED])
    gh.seed(3, "approved", [labels.APPROVED, labels.PROPOSED])
    tried = []

    def classify(issue):
        tried.append(issue.number)
        raise tick.ProviderUnavailable("connection_error; usage input=0 output=0")

    implemented = []
    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=implemented.append)
    assert tried == [1]
    assert gh.labels(1) == {labels.QUEUED}
    assert gh.labels(2) == {labels.QUEUED}
    assert implemented == []
    assert [(n, "model provider unavailable" in why) for n, _, why in report.failures] == [(1, True)]
    assert gh.issue_comments(1) == []


def test_provider_outage_is_not_retried_inside_the_item():
    gh = FakeGitHub()
    gh.seed(1, "first", [labels.QUEUED])
    attempts = []

    def classify(issue):
        attempts.append(1)
        raise tick.ProviderUnavailable("down")

    tick.run_cycle(gh, classify_fn=classify, implement_fn=None, tries=5)
    assert attempts == [1]


def test_pi_runner_reports_a_connection_error_as_a_provider_outage(monkeypatch):
    class Result:
        returncode, stdout = 1, ""
        stderr = "Pi provider error: failure_category=connection_error; stopReason=error; usage input=0 output=0"

    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(tick.ProviderUnavailable):
        tick.pi_runner("local/model")("prompt", None, False)


def test_pi_runner_other_failures_stay_ordinary_session_failures(monkeypatch):
    class Result:
        returncode, stdout, stderr = 1, "", "tool crashed"

    monkeypatch.setattr(tick.subprocess, "run", lambda *a, **k: Result())
    with pytest.raises(RuntimeError) as caught:
        tick.pi_runner("local/model")("prompt", None, False)
    assert not isinstance(caught.value, tick.ProviderUnavailable)



def _spec_result(outcome="ready", **over):
    from orca_factory.spec import SpecResult

    return SpecResult(outcome, over.pop("number", 1), "t", **{"size": "s", "pr": 9, "spec_dir": "specs/120-t", **over})


def test_spec_stage_takes_one_spec_per_cycle_new_before_approved_oldest_first():
    gh = FakeGitHub()
    gh.seed(1, "new", [labels.SPEC], created="2026-01-02T00:00:00Z")
    gh.seed(2, "older", [labels.SPEC], created="2026-01-01T00:00:00Z")
    gh.seed(3, "approved", [labels.SPEC_REVIEW, labels.SPEC_APPROVED], created="2026-01-01T00:00:00Z")
    seen = []

    def spec_fn(issue):
        seen.append(issue.number)
        return _spec_result(number=issue.number)

    tick.run_cycle(gh, classify_fn=None, implement_fn=None, spec_fn=spec_fn)
    assert seen == [3]
    seen.clear()
    gh.remove_labels(3, labels.SPEC_REVIEW, labels.SPEC_APPROVED)
    tick.run_cycle(gh, classify_fn=None, implement_fn=None, spec_fn=spec_fn)
    assert seen == [2]


def test_spec_outcomes_are_reported_and_the_claim_is_released():
    gh = FakeGitHub()
    gh.seed(1, "small", [labels.SPEC])
    report = tick.run_cycle(
        gh, classify_fn=None, implement_fn=None, spec_fn=lambda i: _spec_result(auto=True, number=1)
    )
    assert gh.labels(1) == {labels.SPEC}
    assert report.spec_prs == [(1, "small", 9, "ready; small, handed to the implement stage")]
    gh.remove_labels(1, labels.SPEC)
    gh.seed(2, "big", [labels.SPEC])
    report = tick.run_cycle(
        gh,
        classify_fn=None,
        implement_fn=None,
        spec_fn=lambda i: _spec_result("review", number=2, size="l", reasons=["3 user stories"]),
    )
    assert report.spec_prs == [(2, "big", 9, "waiting for your read (l: 3 user stories)")]
    body = tick.format_digest(report)[1]
    assert "Spec PRs" in body and "PR #9" in body and "waiting for your read" in body


def test_spec_that_needs_a_maintainer_lands_in_needs_you():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.SPEC])
    report = tick.run_cycle(
        gh, classify_fn=None, implement_fn=None, spec_fn=lambda i: _spec_result("human", reason="2 critical findings")
    )
    assert report.failures == [(1, "x", "2 critical findings")]


def test_spec_failures_park_after_the_retry_cap_like_any_other_item():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.SPEC])
    calls = []

    def boom(issue):
        calls.append(1)
        raise RuntimeError("the specify step did not write spec.md")

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, spec_fn=boom)
    assert len(calls) == tick.MAX_TRIES and labels.HUMAN in gh.labels(1) and labels.SPEC not in gh.labels(1)
    assert "spec.md" in report.failures[0][2]


def test_spec_stage_stops_on_a_provider_outage_and_leaves_the_issue_where_it_was():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.SPEC])

    def down(issue):
        raise tick.ProviderUnavailable("down")

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, spec_fn=down)
    assert labels.SPEC in gh.labels(1) and labels.WIP not in gh.labels(1) and report.provider_down


def test_a_small_spec_is_implemented_in_the_same_cycle():
    gh = FakeGitHub()
    gh.seed(1, "small", [labels.SPEC])

    def spec_fn(issue):
        gh.remove_labels(1, labels.SPEC)
        gh.add_labels(1, labels.PROPOSED, labels.SIZE_S, labels.APPROVED)
        return _spec_result(auto=True, number=1)

    built = []
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=lambda i: built.append(i.number) or 77, spec_fn=spec_fn)
    assert built == [1] and report.opened == [(1, "small", 77)]


def test_dry_run_lists_the_specs_it_would_write_and_writes_nothing():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.SPEC])
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, dry_run=True)
    assert report.planned_spec == [(1, "x")] and labels.WIP not in gh.labels(1)


def test_revising_a_spec_backed_plan_is_refused_with_a_pointer_to_the_spec_pr():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.PROPOSED, labels.REVISE])
    gh.comment(1, "**Plan** (kind: feature, size: s, spec: specs/120-x)\n\nBuild it.")
    gh.comment(1, "please change the tasks")
    called = []
    fn = tick.revise_guard(gh, lambda issue: called.append(1))
    result = fn(gh.issue(1))
    assert called == [] and result.outcome == "human"
    assert gh.labels(1) == {labels.PROPOSED}
    assert "spec PR" in gh.issue_comments(1)[-1]
    gh.seed(2, "y", [labels.PROPOSED, labels.REVISE])
    gh.comment(2, "**Plan** (kind: bug, size: s)\n\nplain")
    fn(gh.issue(2))
    assert called == [1]



def test_revise_and_classify_caps_are_independent():
    gh = FakeGitHub()
    for n in range(1, 4):
        gh.seed(n, f"rev{n}", [labels.PROPOSED, labels.REVISE])
    for n in range(10, 16):
        gh.seed(n, f"new{n}", [labels.QUEUED])
    revised, classified = [], []

    def revise(issue):
        revised.append(issue.number)
        gh.remove_labels(issue.number, labels.REVISE)
        return ClassifyResult("plan", issue.number, issue.title)

    def classify(issue):
        classified.append(issue.number)
        gh.remove_labels(issue.number, labels.QUEUED)
        return ClassifyResult("plan", issue.number, issue.title)

    tick.run_cycle(gh, classify_fn=classify, implement_fn=None, revise_fn=revise, classify_cap=4, revise_cap=1)
    assert len(revised) == 1 and len(classified) == 4


def test_revise_cap_defaults_to_the_classify_cap():
    gh = FakeGitHub()
    for n in range(1, 9):
        gh.seed(n, f"rev{n}", [labels.PROPOSED, labels.REVISE])
    seen = []
    tick.run_cycle(
        gh,
        classify_fn=None,
        implement_fn=None,
        revise_fn=lambda i: seen.append(i) or ClassifyResult("plan", i.number, ""),
    )
    assert len(seen) == tick.CLASSIFY_CAP


def test_main_passes_the_cap_flags_through(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from orca_factory import github

    captured = {}
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    lock = ["--lock", str(tmp_path / "lock")]
    tick.main(["--model", "m", *lock, "--classify-cap", "16", "--revise-cap", "0", "--spec-cap", "2"])
    assert (captured["classify_cap"], captured["revise_cap"], captured["spec_cap"]) == (16, 0, 2)
    captured.clear()
    tick.main(["--model", "m", *lock])
    assert captured["classify_cap"] == tick.CLASSIFY_CAP and captured["revise_cap"] is None
    assert captured["spec_cap"] == tick.SPEC_CAP



def test_main_passes_the_batch_flags_through(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from orca_factory import github

    captured = {}
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    lock = ["--lock", str(tmp_path / "lock")]
    tick.main(["--model", "m", *lock, "--implement-cap", "6", "--issues", "1056,1107,943", "--implement-only"])
    assert captured["implement_cap"] == 6
    assert captured["issue_filter"] == [1056, 1107, 943]
    assert captured["classify_fn"] is None and captured["spec_fn"] is None and captured["revise_fn"] is None
    captured.clear()
    tick.main(["--model", "m", *lock])
    assert captured["implement_cap"] == tick.IMPLEMENT_CAP and captured["issue_filter"] is None
    assert captured["classify_fn"] is not None


def test_issues_filter_targets_and_orders_the_implement_stage():
    gh = FakeGitHub()
    for n in range(1, 6):
        gh.seed(n, f"i{n}", [labels.PROPOSED, labels.APPROVED], created=f"2026-01-0{n}T00:00:00Z")
    done = []
    report = tick.run_cycle(
        gh,
        classify_fn=None,
        implement_fn=lambda i: done.append(i.number) or 900 + i.number,
        implement_cap=5,
        issue_filter=[4, 2],
    )
    assert done == [4, 2]
    assert [n for n, _, _ in report.opened] == [4, 2]
    assert labels.APPROVED in gh.labels(1) and labels.APPROVED in gh.labels(5)


def test_issues_filter_targets_the_classify_stage():
    gh = FakeGitHub()
    for n in range(1, 9):
        gh.seed(n, f"q{n}", [labels.QUEUED], created=f"2026-01-0{n}T00:00:00Z")
    report = tick.run_cycle(gh, classify_fn=_classify_ok(gh), implement_fn=None, issue_filter=[7, 3])
    assert [n for n, _ in report.plans] == [7, 3]
    assert labels.QUEUED in gh.labels(1) and labels.QUEUED in gh.labels(8)


def test_dry_run_lists_only_the_filtered_issues():
    gh = FakeGitHub()
    for n in range(1, 6):
        gh.seed(n, f"q{n}", [labels.QUEUED], created=f"2026-01-0{n}T00:00:00Z")
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, dry_run=True, issue_filter=[5, 2])
    assert [n for n, _ in report.planned_classify] == [5, 2]


def test_implement_only_cycle_leaves_queued_issues_alone():
    gh = FakeGitHub()
    gh.seed(9, "new bug", [labels.QUEUED])
    gh.seed(1, "approved", [labels.PROPOSED, labels.APPROVED])
    built = []
    report = tick.run_cycle(
        gh, classify_fn=None, implement_fn=lambda i: built.append(i.number) or 800 + i.number, issue_filter=[1]
    )
    assert built == [1]
    assert gh.labels(9) == {labels.QUEUED}
    assert report.plans == []


def test_implement_stage_runs_that_many_builds_at_once():
    import threading

    gh = FakeGitHub()
    for n in (1, 2):
        gh.seed(n, f"i{n}", [labels.PROPOSED, labels.APPROVED])
    barrier = threading.Barrier(2, timeout=5)

    def implement(issue):
        barrier.wait()
        return 800 + issue.number

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=implement, implement_cap=2, concurrency=2)
    assert sorted(n for n, _, _ in report.opened) == [1, 2] and not report.failures


def test_classify_runs_that_many_sessions_at_once():
    import threading

    gh = FakeGitHub()
    for n in range(1, 7):
        gh.seed(n, f"q{n}", [labels.QUEUED])
    live, peak, lock = 0, 0, threading.Lock()
    barrier = threading.Barrier(2, timeout=5)

    def classify(issue):
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        if issue.number <= 2:
            barrier.wait()
        with lock:
            live -= 1
        gh.remove_labels(issue.number, labels.QUEUED)
        return ClassifyResult("plan", issue.number, issue.title)

    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=None, classify_cap=6, concurrency=2)
    assert peak == 2 and len(report.plans) == 6 and not report.failures


def test_concurrent_outage_stops_new_work_and_leaves_the_rest_queued():
    gh = FakeGitHub()
    for n in range(1, 9):
        gh.seed(n, f"q{n}", [labels.QUEUED])
    started = []

    def classify(issue):
        started.append(issue.number)
        raise tick.ProviderUnavailable("down")

    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=None, classify_cap=8, concurrency=2)
    assert report.provider_down and len(started) <= 2
    assert all(labels.QUEUED in gh.labels(n) and labels.WIP not in gh.labels(n) for n in range(1, 9))


def test_main_passes_concurrency(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from orca_factory import github

    captured = {}
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    lock = ["--lock", str(tmp_path / "lock")]
    tick.main(["--model", "m", *lock, "--concurrency", "3"])
    assert captured["concurrency"] == 3
    tick.main(["--model", "m", *lock])
    assert captured["concurrency"] == 2


def test_review_runner_passes_execution_tools_and_write_mode_keeps_bash(monkeypatch):
    from orca_factory._agent_runner import EXEC_TOOLS, WRITE_TOOLS


    assert "bash" in EXEC_TOOLS and "edit" not in EXEC_TOOLS
    assert "bash" in WRITE_TOOLS

    commands = []

    class Result:
        returncode, stdout, stderr = 0, "", ""

    Result.stdout = "ok"
    monkeypatch.setattr(tick.subprocess, "run", lambda argv, **k: commands.append(argv) or Result())
    tick.pi_runner("m", tools=EXEC_TOOLS)("p", None, False)
    assert "--tools" in commands[-1] and commands[-1][commands[-1].index("--tools") + 1] == EXEC_TOOLS

    tick.pi_runner("m")("p", None, True)
    assert "--tools" not in commands[-1]


def test_dry_run_main_runs_end_to_end(monkeypatch, tmp_path, capsys):
    """--dry-run passes is_live=None historically and crashed in _eligible ('NoneType' not callable)."""
    from contextlib import nullcontext

    from orca_factory import github

    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "is_live_factory_session", lambda: (lambda number: False))
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    assert tick.main(["--dry-run", "--lock", str(tmp_path / "lock")]) == 0
    out = capsys.readouterr().out
    assert "classify:" in out and "implement:" in out and "spec:" in out


def test_drain_refills_a_worker_the_moment_one_finishes(tmp_path):
    """Rolling pool: the orchestrator opens the next item while slow builders are still running."""
    import threading

    gh = FakeGitHub()
    for n in (1, 2, 3):
        gh.seed(n, f"i{n}", [labels.PROPOSED, labels.APPROVED])
    first_done, third_started = threading.Event(), threading.Event()
    order = []
    lock = threading.Lock()
    first_waits, third_waits = [], []

    def implement(issue):
        with lock:
            order.append(issue.number)
        if issue.number == 1:
            first_done.set()
        if issue.number == 3:
            third_started.set()
        if issue.number == 2:
            first_waits.append(first_done.wait(timeout=5))
            third_waits.append(third_started.wait(timeout=5))
        return 800 + issue.number, True

    tick.drain_approved(gh, implement_fn=implement, concurrency=2, tries=1, is_live=lambda number: False)
    assert first_waits == [True], "item 1 never finished"
    assert third_waits == [True], "drain waited for item 2 before opening item 3"
    assert sorted(order) == [1, 2, 3]


def test_unresolved_convergence_is_advisory_and_does_not_park_the_issue():
    """Convergence is advisory (the PR body carries the table): CI and review gate, no triage:human."""
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.PROPOSED, labels.APPROVED])
    report = tick.CycleReport()
    tick._build_one(gh, gh.list_issues(labels.APPROVED)[0], lambda i: (501, False), 1, report)
    assert report.opened == [(1, "a", 501)] and report.failures == []
    issue_labels = gh.labels(1)
    assert labels.HUMAN not in issue_labels and labels.APPROVED not in issue_labels and labels.WIP not in issue_labels


def test_unresolved_convergence_holds_the_pr_and_records_the_reason():
    """Plan completeness is a gate for a ready PR: an unconverged build opens held, with the reason on the issue."""
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.PROPOSED, labels.APPROVED])
    report = tick.CycleReport()
    converged = implement.Convergence(({"item": "Linux build", "status": "unmet", "evidence": "CS0117"},))
    tick._build_one(gh, gh.list_issues(labels.APPROVED)[0], lambda i: (501, converged), 1, report)
    assert report.opened == [(1, "a", 501)] and report.failures == []
    assert "hold" in gh.labels(501)
    joined = " ".join(body for n, body in gh.comments if n == 1)
    assert "held" in joined and "Linux build" in joined
    issue_labels = gh.labels(1)
    assert labels.HUMAN not in issue_labels and labels.APPROVED not in issue_labels and labels.WIP not in issue_labels


def test_resolved_convergence_opens_a_ready_pr_without_hold():
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.PROPOSED, labels.APPROVED])
    report = tick.CycleReport()
    converged = implement.Convergence(({"item": "everything", "status": "met", "evidence": "ok"},))
    tick._build_one(gh, gh.list_issues(labels.APPROVED)[0], lambda i: (501, converged), 1, report)
    assert "hold" not in gh.labels(501)
    assert not any("held" in body for n, body in gh.comments if n == 1)


def test_plan_approved_alone_builds_without_plan_proposed():
    """The swap-drops-approval trap: approving by swapping plan:proposed away must not discard the approval."""
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.APPROVED])
    report = tick.CycleReport()
    tick._build_one(gh, gh.list_issues(labels.APPROVED)[0], lambda i: (501, True), 1, report)
    assert report.opened == [(1, "a", 501)]
    assert gh.labels(1) == set()
    assert not any("ignored" in body for n, body in gh.comments if n == 1)


def test_resolved_convergence_discharges_the_plan():
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.PROPOSED, labels.APPROVED])
    report = tick.CycleReport()
    tick._build_one(gh, gh.list_issues(labels.APPROVED)[0], lambda i: (501, True), 1, report)
    assert report.opened == [(1, "a", 501)] and not report.failures
    issue_labels = gh.labels(1)
    assert labels.APPROVED not in issue_labels and labels.PROPOSED not in issue_labels


def test_drain_stops_dispatching_after_a_provider_outage():
    gh = FakeGitHub()
    for n in (1, 2, 3):
        gh.seed(n, f"i{n}", [labels.PROPOSED, labels.APPROVED])
    started = []

    def implement(issue):
        started.append(issue.number)
        raise tick.ProviderUnavailable("model down")

    report = tick.drain_approved(gh, implement_fn=implement, concurrency=2, tries=1, is_live=lambda number: False)
    assert sorted(started) in ([1, 2], [1])
    assert report.provider_down is True
    assert all(labels.WIP not in gh.labels(n) for n in (1, 2, 3))
    assert 3 not in started


def test_drain_returns_immediately_when_the_queue_is_empty():
    gh = FakeGitHub()
    report = tick.drain_approved(
        gh, implement_fn=lambda i: pytest.fail("nothing to build"), concurrency=2, tries=1, is_live=lambda number: False
    )
    assert report.opened == [] and not report.failures


def test_main_passes_the_drain_flag_through(monkeypatch, tmp_path):
    from contextlib import nullcontext

    from orca_factory import github

    captured = {}
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "drain_approved", lambda *a, **k: captured.update(k) or tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    tick.main(["--model", "m", "--drain", "--concurrency", "3", "--lock", str(tmp_path / "lock")])
    assert captured["concurrency"] == 3


def test_main_reaps_orphan_sessions_only_while_holding_the_tick_lock_and_keeps_dispatched_workers(
    monkeypatch, tmp_path, no_live_reaper
):
    from contextlib import nullcontext

    from orca_factory import github, orca_workers

    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "run_cycle", lambda *a, **k: tick.CycleReport())
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    state = tmp_path / "dispatches.json"
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(state))
    orca_workers.record(1055, {"dispatch": "ctx_1", "terminal": "term_worker"}, state)
    lock = tmp_path / "lock"
    tick.main(["--model", "m", "--lock", str(lock)])
    assert no_live_reaper == [{"keep": frozenset({"term_worker"}), "notify": tick.orchestrator_notify}]
    import fcntl

    with lock.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        tick.main(["--model", "m", "--lock", str(lock)])
    assert len(no_live_reaper) == 1


def test_a_test_that_reaches_for_the_real_orca_fails_loudly():
    from orca_factory import orca_pane

    with pytest.raises(FileNotFoundError, match="forbidden-in-tests"):
        orca_pane.orca_json(["terminal", "list"])


def test_drain_never_rebuilds_an_issue_whose_approved_label_still_lists(monkeypatch):
    gh = FakeGitHub()
    for n in (1, 2):
        gh.seed(n, f"i{n}", [labels.PROPOSED, labels.APPROVED])
    real_remove = gh.remove_labels
    monkeypatch.setattr(gh, "remove_labels", lambda number, *names: real_remove(number, *[x for x in names if x != labels.APPROVED]))
    built = []

    def implement(issue):
        built.append(issue.number)
        return 900 + issue.number, True

    tick.drain_approved(gh, implement_fn=implement, concurrency=1, tries=1, is_live=lambda number: False)
    assert sorted(built) == [1, 2]
