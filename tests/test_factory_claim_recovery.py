import json

import pytest
from factory_fakes import FakeGitHub

from orca_factory import labels, orca_workers, tick
from orca_factory.classify import ClassifyResult


@pytest.fixture(autouse=True)
def _herdr_backend_unless_a_test_says_orca(monkeypatch):
    """The herdr tests inject a herdr fake; without this pin they would ask the real Orca for its terminals."""
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "herdr")


def test_crashed_claim_is_released_and_item_resumes_without_duplicate_comment():
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    seen = []

    def classify(issue):
        seen.append(issue.number)
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED)
        return ClassifyResult("plan", issue.number, issue.title)

    report = tick.run_cycle(gh, classify_fn=classify, implement_fn=None)
    assert report.recovered == [1]
    assert seen == [1]
    assert gh.labels(1) == {labels.PROPOSED}
    assert gh.comments == []


def test_live_claim_is_left_alone_and_never_double_run():
    gh = FakeGitHub()
    gh.seed(1, "live", [labels.QUEUED, labels.WIP])
    seen = []
    report = tick.run_cycle(
        gh, classify_fn=lambda issue: seen.append(issue.number), implement_fn=None, is_live=lambda n: True
    )
    assert seen == [] and report.recovered == []
    assert gh.labels(1) == {labels.QUEUED, labels.WIP}


def test_claim_is_set_during_run_and_cleared_after():
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.QUEUED])
    during = {}

    def classify(issue):
        during["labels"] = gh.labels(1)
        gh.remove_labels(1, labels.QUEUED)
        gh.add_labels(1, labels.PROPOSED)
        return ClassifyResult("plan", issue.number, issue.title)

    tick.run_cycle(gh, classify_fn=classify, implement_fn=None)
    assert during["labels"] == {labels.QUEUED, labels.WIP}
    assert gh.labels(1) == {labels.PROPOSED}


def _classify_ok_for(gh):
    def classify(issue):
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED)
        return ClassifyResult("plan", issue.number, issue.title)

    return classify


def test_live_herdr_factory_session_blocks_claim_recovery(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "herdr")
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    lane_dir = tmp_path / "factory-1"
    lane_dir.mkdir()

    def herdr(args):
        return {"agents": [{"name": "factory-cafe1234", "agent_status": "working", "cwd": str(lane_dir)}]}

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=tick.is_live_factory_session(herdr))
    assert report.recovered == []
    assert gh.labels(1) == {labels.QUEUED, labels.WIP}


def test_herdr_agent_for_another_issue_does_not_keep_issue_1_live(tmp_path, monkeypatch):
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "herdr")
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    other_dir = tmp_path / "factory-2"
    other_dir.mkdir()
    prefix_dir = tmp_path / "factory-12"
    prefix_dir.mkdir()

    def herdr(args):
        return {
            "agents": [
                {"name": "factory-2", "agent_status": "working", "cwd": str(other_dir)},
                {"name": "factory-12", "agent_status": "working", "cwd": str(prefix_dir)},
            ]
        }

    live = tick.is_live_factory_session(herdr)
    assert live(1) is False
    assert live(2) is True
    assert live(12) is True
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=live)
    assert report.recovered == [1]
    assert gh.labels(1) == {labels.QUEUED}


def _orca_lane(tmp_path, monkeypatch, *terminals):
    """An Orca lane root with factory-1 on disk and `terminals` (worktree name, title) listed in it."""
    from orca_factory import orca_pane

    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(orca_pane, "ORCA_LANE_ROOT", tmp_path)
    (tmp_path / "factory-1").mkdir(exist_ok=True)
    listing = {"terminals": [{"worktreeId": f"r::{tmp_path}/{name}", "title": title} for name, title in terminals]}
    return tick.is_live_factory_session(orca=lambda args: listing)


def test_an_untitled_shell_in_a_factory_worktree_is_not_a_live_orca_session(tmp_path, monkeypatch):
    live = _orca_lane(tmp_path, monkeypatch, ("factory-1", None))
    assert live(1) is False


def test_a_completed_orca_lane_session_does_not_block_settling_its_worktree(tmp_path, monkeypatch):
    from orca_factory import pane

    sessions = tmp_path / "sessions"
    (tmp_path / "factory-1").mkdir(exist_ok=True)
    log = sessions / ("--" + str(tmp_path / "factory-1").strip("/").replace("/", "-") + "--")
    log.mkdir(parents=True)
    (log / "s.jsonl").write_text(
        json.dumps({"message": {"role": "assistant", "content": "done\nFACTORY-BUILD-DONE"}}) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    live = _orca_lane(tmp_path, monkeypatch, ("factory-1", "\u03c0 - factory-1"))
    assert live(1) is False


def test_live_orca_factory_session_blocks_claim_recovery(tmp_path, monkeypatch):
    """Orca backend: a live pi terminal in the issue's lane outlives a killed tick."""
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    live = _orca_lane(tmp_path, monkeypatch, ("factory-1", "\u280b \u03c0 - factory-1"))
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=live)
    assert report.recovered == []
    assert gh.labels(1) == {labels.QUEUED, labels.WIP}


def test_a_dispatched_worker_terminal_counts_as_live_and_only_for_its_own_issue(tmp_path, monkeypatch):
    """The worker is titled worker-task_..., not with the pi marker; and a live lane for issue 2 is not issue 1's."""
    live = _orca_lane(tmp_path, monkeypatch, ("factory-1", "worker-task_856c5b0c8dc8"), ("factory-2", "\u03c0 - x"))
    (tmp_path / "factory-2").mkdir()
    assert live(1) is True and live(2) is True and live(3) is False
    only_two = _orca_lane(tmp_path, monkeypatch, ("factory-2", "\u03c0 - x"))
    assert only_two(1) is False


def test_user_terminal_in_a_factory_worktree_does_not_block_orca_recovery(tmp_path, monkeypatch):
    """Only pi agent terminals count: a plain shell in a factory worktree is not a live session."""
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    live = _orca_lane(tmp_path, monkeypatch, ("factory-1", "user in dev-host \u276f"))
    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=live)
    assert report.recovered == [1]
    assert gh.labels(1) == {labels.QUEUED}


def test_zombie_registration_with_deleted_cwd_does_not_block(tmp_path):
    """A pane outliving its build worktree cannot finish; it must not block dispatch forever (#1107)."""
    gh = FakeGitHub()
    gh.seed(1, "stale pane", [labels.PROPOSED, labels.APPROVED, labels.WIP])

    def herdr(args):
        return {"agents": [{"name": "factory-043d41af", "agent_status": "working", "cwd": "/tmp/factory-old/wt (deleted)"}]}

    report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=tick.is_live_factory_session(herdr))
    assert report.recovered == [1]


def test_idle_or_foreign_herdr_agents_do_not_block_recovery():
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])

    def herdr(args):
        return {
            "agents": [
                {"name": "factory-cafe1234", "agent_status": "idle"},
                {"name": "other-agent", "agent_status": "working"},
            ]
        }

    report = tick.run_cycle(
        gh, classify_fn=_classify_ok_for(gh), implement_fn=None, is_live=tick.is_live_factory_session(herdr)
    )
    assert report.recovered == [1]
    assert gh.labels(1) == {labels.PROPOSED}


def test_herdr_unavailable_falls_back_to_claim_label_recovery():
    from orca_factory import pane

    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])

    def herdr(args):
        raise pane.HerdrError("herdr down")

    report = tick.run_cycle(
        gh, classify_fn=_classify_ok_for(gh), implement_fn=None, is_live=tick.is_live_factory_session(herdr)
    )
    assert report.recovered == [1]


def test_a_tick_skips_an_issue_another_tick_holds_the_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "x", [labels.QUEUED])
    seen = []
    with orca_workers.claim(1):
        tick.run_cycle(gh, classify_fn=lambda issue: seen.append(issue.number), implement_fn=None)
    assert seen == []
    assert gh.labels(1) == {labels.QUEUED}


def test_two_ticks_take_disjoint_issues(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.QUEUED])
    gh.seed(2, "b", [labels.QUEUED])
    seen = []

    def classify(issue):
        seen.append(issue.number)
        gh.remove_labels(issue.number, labels.QUEUED)
        gh.add_labels(issue.number, labels.PROPOSED)
        return ClassifyResult("plan", issue.number, issue.title)

    with orca_workers.claim(1):
        tick.run_cycle(gh, classify_fn=classify, implement_fn=None)
    assert seen == [2]
    assert gh.labels(1) == {labels.QUEUED}
    assert gh.labels(2) == {labels.PROPOSED}


def test_recovery_spare_an_issue_another_tick_holds_the_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "crashed", [labels.QUEUED, labels.WIP])
    with orca_workers.claim(1):
        report = tick.run_cycle(gh, classify_fn=None, implement_fn=None, is_live=lambda n: False)
    assert report.recovered == []
    assert gh.labels(1) == {labels.QUEUED, labels.WIP}


def test_the_implement_stage_skips_an_issue_another_tick_holds_the_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "a", [labels.PROPOSED, labels.APPROVED])
    gh.seed(2, "b", [labels.PROPOSED, labels.APPROVED])
    built = []
    with orca_workers.claim(1):
        report = tick.run_cycle(gh, classify_fn=None, implement_fn=lambda issue: built.append(issue.number) or (99, True))
    assert built == [2]
    assert report.failures == [] and report.opened == [(2, "b", 99)]
    assert gh.labels(1) == {labels.PROPOSED, labels.APPROVED}


def test_the_settle_stage_skips_a_build_another_tick_holds_the_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "held", [labels.PROPOSED, labels.APPROVED, labels.WIP])
    orca_workers.record(1, {"dispatch": "ctx_1"})
    settled = []
    with orca_workers.claim(1):
        report = tick.run_cycle(
            gh,
            classify_fn=None,
            implement_fn=lambda issue: settled.append(issue.number) or (99, True),
            dispatch_state=orca_workers,
            tries=1,
        )
    assert settled == []
    assert report.failures == [] and report.opened == [] and report.building == []
    assert orca_workers.dispatches() == {1: {"dispatch": "ctx_1"}}
    assert gh.labels(1) == {labels.PROPOSED, labels.APPROVED, labels.WIP}


def test_the_drain_pool_skips_an_issue_another_tick_holds_the_claim(tmp_path, monkeypatch):
    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "d.json"))
    monkeypatch.setattr(tick, "_claim_lock", orca_workers.claim)
    gh = FakeGitHub()
    gh.seed(1, "held elsewhere", [labels.PROPOSED, labels.APPROVED])
    gh.seed(2, "mine", [labels.PROPOSED, labels.APPROVED])
    built = []

    def implement(issue):
        built.append(issue.number)
        return 99, True

    with orca_workers.claim(1):
        drain = tick.drain_approved(gh, implement, concurrency=2, tries=1, is_live=lambda number: False)
    assert built == [2]
    assert drain.failures == [] and drain.opened == [(2, "mine", 99)]
    assert gh.labels(1) == {labels.PROPOSED, labels.APPROVED}
