from __future__ import annotations

from pathlib import Path

from factory_fakes import FakeGitHub

from orca_factory import classify, labels, telemetry, tick


def _plan_comment(files: list[str]) -> str:
    items = "\n".join(f"- `{p}` (modify): change" for p in files)
    return f"**Plan** (kind: refactor, size: m)\n\n## Files\n\n{items}\n"


def test_classify_apply_auto_splits_refactor_manifest() -> None:
    gh = FakeGitHub()
    gh.seed(10, "Big refactor", [labels.QUEUED])
    issue = gh.get_issue(10)
    verdict = {
        "outcome": "human",
        "kind": "refactor",
        "reason": "too large",
        "split_manifest": {
            "slices": [
                {"id": "a", "title": "Slice A", "size": "s", "body": "First slice"},
                {"id": "b", "title": "Slice B", "size": "m", "body": "Second slice", "depends_on": ["a"]},
            ],
        },
    }
    res = classify._apply(gh, issue, verdict, None)
    assert res.outcome == "human"
    assert "auto-split into 2 queued slices" in (res.reason or "")
    created = [n for n in gh.issues if n != 10]
    assert len(created) == 2
    assert f"Depends on: #{created[0]}" in gh.issues[created[1]]["body"]
    assert labels.QUEUED in gh.labels(created[0])
    assert labels.QUEUED in gh.labels(created[1])


def test_classify_apply_renders_proposal_for_feature_manifest() -> None:
    gh = FakeGitHub()
    gh.seed(11, "Big feature", [labels.QUEUED])
    verdict = {
        "outcome": "human",
        "kind": "feature",
        "reason": "needs product call",
        "split_manifest": {
            "slices": [
                {"id": "a", "title": "Slice A", "size": "m", "body": "First"},
                {"id": "b", "title": "Slice B", "size": "m", "body": "Second", "depends_on": ["a"]},
            ],
            "open_questions": ["Which mode is default?"],
        },
    }
    res = classify._apply(gh, gh.get_issue(11), verdict, None)
    assert "Which mode is default?" in (res.reason or "")
    assert len(gh.issues) == 1


def test_implement_stage_uses_overlap_scheduler_when_concurrent(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv("FACTORY_TELEMETRY_PATH", str(ledger))
    gh = FakeGitHub()
    gh.seed(1, "Edit A", [labels.PROPOSED, labels.APPROVED, labels.SIZE_M])
    gh.seed(2, "Overlap A", [labels.PROPOSED, labels.APPROVED, labels.SIZE_M])
    gh.seed(3, "Disjoint B", [labels.PROPOSED, labels.APPROVED, labels.SIZE_M])
    gh.comments.extend([
        (1, _plan_comment(["tools/factory/a.py"])),
        (2, _plan_comment(["tools/factory/a.py"])),
        (3, _plan_comment(["tools/factory/b.py"])),
    ])
    gh.issue_comments = lambda n: [body for num, body in gh.comments if num == n]
    built: list[int] = []

    def impl(issue):
        built.append(issue.number)
        return (500 + issue.number, True)

    report = tick.CycleReport()
    tick._implement_stage(gh, impl, lambda _n: False, False, 2, 1, report, concurrency=2)
    assert sorted(built) == [1, 3]
    events = telemetry.load_events(ledger)
    assert {e.issue for e in events} == {1, 3}
    assert all(e.stage == "implement" for e in events)
    assert all(e.outcome == "opened" for e in events)
    assert all(e.outcome in telemetry.SUCCESS_OUTCOMES for e in events)


def test_implement_stage_defers_candidate_overlapping_a_wip_issue(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("FACTORY_TELEMETRY_PATH", str(tmp_path / "telemetry.jsonl"))
    gh = FakeGitHub()
    gh.seed(9, "Building", [labels.PROPOSED, labels.SIZE_M, labels.WIP])
    gh.seed(1, "Overlap", [labels.PROPOSED, labels.APPROVED, labels.SIZE_M])
    gh.seed(3, "Disjoint", [labels.PROPOSED, labels.APPROVED, labels.SIZE_M])
    gh.comments.extend([
        (9, _plan_comment(["tools/factory/a.py"])),
        (1, _plan_comment(["tools/factory/a.py"])),
        (3, _plan_comment(["tools/factory/b.py"])),
    ])
    gh.issue_comments = lambda n: [body for num, body in gh.comments if num == n]
    built: list[int] = []

    def impl(issue):
        built.append(issue.number)
        return (500 + issue.number, True)

    tick._implement_stage(gh, impl, lambda _n: False, False, 2, 1, tick.CycleReport(), concurrency=2)
    assert built == [3]


def test_spec_outcomes_ready_and_review_count_as_success() -> None:
    for outcome in ("ready", "review"):
        summary = telemetry.summarize_kaizen([
            telemetry.TelemetryEvent("2026-12-20T12:00:00Z", 1, "spec", "pi", "m", outcome),
        ])
        assert summary["by_stage"]["spec"]["success"] == 1


def test_run_cycle_invokes_reaper_when_not_dry_run(tmp_path: Path, monkeypatch) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    monkeypatch.setenv("FACTORY_TELEMETRY_PATH", str(ledger))
    called: list[str] = []

    def fake_reap(root, repo_root):
        called.append(f"{root}:{repo_root}")
        return tick.worktree_reaper.ReapReport((), (), (), ())

    monkeypatch.setattr(tick.worktree_reaper, "reap_stale_worktrees", fake_reap)
    gh = FakeGitHub()
    tick.run_cycle(gh, lambda _i: None, lambda _i: (1, True), dry_run=True)
    assert called == []
    tick.run_cycle(gh, lambda _i: None, lambda _i: (1, True), dry_run=False)
    assert called == [f"{tmp_path / 'factory' / 'worktrees'}:{tick.github.REPO_ROOT}"]
