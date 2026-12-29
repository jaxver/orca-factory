"""Dispatch-and-settle worker builds: IssueBuild.run, the Orca inbox rules, and the tick's settle stage."""

from __future__ import annotations

import fcntl
import json
import subprocess
import tempfile
import uuid
from pathlib import Path

import pytest
from factory_fakes import FakeGitHub

from orca_factory import orca_workers, tick
from orca_factory.implement import BuildInFlight

DISPATCH = "ctx_1"


def _msg(kind, mid, seq, body="", **payload):
    """A message as `orchestration inbox --full` returns it: payload is a JSON string once parsed by the runner."""
    return {"id": mid, "type": kind, "body": body, "subject": body, "sequence": seq, "thread_id": None,
            "to_handle": "run:run_1", "payload": json.dumps({"dispatchId": DISPATCH, **payload})}


def _reply(to_message, seq):
    return {"id": f"r{seq}", "type": "status", "body": "blue", "sequence": seq, "thread_id": to_message["id"],
            "to_handle": f"dispatch:{DISPATCH}", "payload": None}


class FakeOrca:
    def __init__(self, messages=(), show=None):
        self.calls: list[list[str]] = []
        self.messages, self.show = list(messages), show or {"state": "ready", "liveness": "live"}

    def __call__(self, args):
        self.calls.append(list(args))
        if args[:2] == ["orchestration", "run-list"]:
            return {"runs": [{"id": "run_1", "objective": "factory builds"}]}
        if args[:2] == ["orchestration", "worker-start"]:
            return {"dispatchId": DISPATCH, "terminal": "term_w1"}
        if args[:2] == ["orchestration", "inbox"]:
            return {"messages": [dict(m) for m in self.messages]}
        if args[:2] == ["orchestration", "worker-show"]:
            return dict(self.show)
        return {}

    def ran(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


def _build(orca, tmp_path, number=870, notify=None, **kw):
    return orca_workers.IssueBuild(
        "anthropic/claude-sonnet-5-5", "anthropic/claude-opus-4-1", number, orca=orca, notify=notify,
        state_file=tmp_path / "d.json", prepare_lane=lambda *a: None, **kw,
    )


def test_first_call_starts_one_worker_records_it_and_raises_build_in_flight(tmp_path):
    orca = FakeOrca()
    build = _build(orca, tmp_path)
    with pytest.raises(BuildInFlight):
        build.run("build it", "/wt/factory-870", True)
    start = orca.ran("orchestration", "worker-start")[0]
    assert Path(start[start.index("--spec-file") + 1]).read_text() == "build it"
    assert "path:/wt/factory-870" in start and "--model" not in start
    assert orca_workers.dispatches(tmp_path / "d.json")[870]["dispatch"] == DISPATCH
    assert build.in_flight()
    assert ["orchestration", "run-use", "--id", "run_1"] in orca.calls


class LaunchOrca(FakeOrca):
    """An Orca whose worker-start can lose its response, keeping receipts per request ID as the server does."""

    def __init__(self, *, start=None, receipt=None, workers=(), **kw):
        super().__init__(**kw)
        self.start, self.receipt, self.workers = start, receipt or {"state": "absent"}, list(workers)
        self.briefs: list[str] = []

    def __call__(self, args):
        if args[:2] == ["orchestration", "worker-start"]:
            self.briefs.append(Path(_flag(args, "--spec-file")).read_text(encoding="utf-8"))
            if self.start is not None:
                self.calls.append(list(args))
                raise self.start
        result = super().__call__(args)
        if args[:2] == ["orchestration", "request-show"]:
            if isinstance(self.receipt, Exception):
                raise self.receipt
            return {"requestId": _flag(args, "--request"), **self.receipt}
        if args[:2] == ["orchestration", "worker-list"]:
            return {"workers": self.workers}
        return result

    def starts(self):
        return self.ran("orchestration", "worker-start")


LOST = subprocess.TimeoutExpired("orca", 180)
REFUSED = orca_workers.OrcaError("orca orchestration worker-start: no such worktree")
ACCEPTED = {"state": "pending", "receipt": {"accepted": {"dispatchId": DISPATCH}}}
COMPLETED = {"state": "completed", "receipt": {"dispatchId": DISPATCH, "state": "outcome_unknown"}}


def _flag(args, name):
    return args[args.index(name) + 1]


def _tick(orca, tmp_path, prompt="build it", **kw):
    with pytest.raises(BuildInFlight):
        _build(orca, tmp_path, **kw).run(prompt, "/wt/factory-870", True)
    return orca_workers.dispatches(tmp_path / "d.json")[870]


def test_the_brief_reaches_orca_unchanged_through_a_file_whatever_its_size_or_quoting(tmp_path):
    orca, brief = LaunchOrca(), "it's \"quoted\" `$(x)` \u03c0\r\n" + "x" * 300_000
    seen = []
    original = orca.__call__

    def reading(args):
        if args[:2] == ["orchestration", "worker-start"]:
            seen.append(Path(_flag(args, "--spec-file")).read_bytes())
        return original(args)

    _tick(reading, tmp_path, brief)
    assert seen == [brief.encode("utf-8")]
    assert "--spec" not in orca.starts()[0]


@pytest.mark.parametrize("brief", ["", " \n\t "])
def test_a_blank_brief_is_refused_before_anything_is_launched(tmp_path, brief):
    orca = LaunchOrca()
    for runner in (_build(orca, tmp_path).run, _build(orca, tmp_path).run_spec):
        with pytest.raises(orca_workers.OrcaError, match="blank"):
            runner(brief, "/wt/factory-870", True)
    assert orca.calls == [] and orca_workers.dispatches(tmp_path / "d.json") == {}


def test_the_launch_intent_is_durable_before_orca_is_asked_to_start(tmp_path):
    orca = LaunchOrca(start=KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        _build(orca, tmp_path).run("build it", "/wt/factory-870", True)
    entry = orca_workers.dispatches(tmp_path / "d.json")[870]
    assert entry["request"] == _flag(orca.starts()[0], "--retry-request") == str(uuid.UUID(entry["request"]))
    assert "dispatch" not in entry


@pytest.mark.parametrize("receipt", [ACCEPTED, COMPLETED])
@pytest.mark.parametrize("error", [LOST, REFUSED])
def test_a_lost_launch_response_adopts_the_original_dispatch_and_its_terminal(tmp_path, receipt, error):
    show = {"state": "start_unknown", "liveness": "live", "terminal": "term_w1"}
    orca = LaunchOrca(start=error, receipt=receipt, show=show)
    assert _tick(orca, tmp_path)["dispatch"] == DISPATCH
    assert orca_workers.live_terminals(tmp_path / "d.json") == frozenset({"term_w1"})
    _tick(orca, tmp_path)
    assert len(orca.starts()) == 1


@pytest.mark.parametrize("receipt", [{"state": "pending"}, orca_workers.OrcaError("runtime_unavailable"), LOST])
def test_an_unresolved_launch_is_held_and_later_adopted_without_a_second_start(tmp_path, capsys, receipt):
    orca = LaunchOrca(start=LOST, receipt=receipt)
    notes = []
    for _ in range(3):
        assert "dispatch" not in _tick(orca, tmp_path, notify=lambda t, b: notes.append(b))
    assert "[lane-ask]" in capsys.readouterr().err and notes
    orca.receipt = COMPLETED
    assert _tick(orca, tmp_path)["dispatch"] == DISPATCH
    assert len(orca.starts()) == 1


def test_a_refused_launch_with_no_receipt_and_no_worker_fails_the_build(tmp_path):
    with pytest.raises(orca_workers.OrcaError, match="no such worktree"):
        _build(LaunchOrca(start=REFUSED), tmp_path).run("build it", "/wt/factory-870", True)
    assert not _build(FakeOrca(), tmp_path).in_flight()
    assert not list(tmp_path.rglob("*.md"))


@pytest.mark.parametrize("error", [LOST, orca_workers.OrcaError("orca orchestration worker-start: runtime_timeout")])
def test_an_absent_receipt_cannot_prove_an_ambiguous_launch_never_happened(tmp_path, error):
    orca = LaunchOrca(start=error)
    pending = _tick(orca, tmp_path, "the first brief")
    orca.start = None
    assert _tick(orca, tmp_path, "a different brief") == pending
    assert len(orca.starts()) == 1
    assert orca.briefs == ["the first brief"]
    orca.receipt = COMPLETED
    assert _tick(orca, tmp_path)["dispatch"] == DISPATCH


@pytest.mark.parametrize("state", ["starting", "ready", "start_unknown", "stopping", "stop_unknown"])
def test_an_unsettled_worker_in_the_lane_blocks_the_replay(tmp_path, state):
    worker = {"dispatchId": "ctx_9", "state": state, "liveness": "unverifiable", "workspace": "repo::/wt/factory-870"}
    orca = LaunchOrca(start=REFUSED, workers=[worker])
    for _ in range(2):
        assert "dispatch" not in _tick(orca, tmp_path)
    assert len(orca.starts()) == 1


def test_a_settled_worker_with_a_pruned_receipt_still_blocks_a_second_launch(tmp_path):
    workers = [{"state": "succeeded", "workspace": "repo::/wt/factory-870"}]
    orca = LaunchOrca(start=LOST, workers=workers)
    pending = _tick(orca, tmp_path)
    orca.start = None
    assert _tick(orca, tmp_path) == pending
    assert len(orca.starts()) == 1


def test_a_launch_recorded_as_failed_fails_the_build_with_its_error(tmp_path):
    receipt = {"state": "completed", "receipt": {"dispatchId": DISPATCH, "state": "failed"}}
    show = {"state": "failed", "liveness": "exited", "lastError": "agent never became ready"}
    with pytest.raises(RuntimeError, match="agent never became ready"):
        _build(LaunchOrca(start=REFUSED, receipt=receipt, show=show), tmp_path).run("p", "/wt/factory-870", True)
    assert not _build(FakeOrca(), tmp_path).in_flight()


def test_a_live_terminal_and_orca_mail_do_not_acknowledge_the_brief_but_the_worker_does(tmp_path, capsys):
    setup = _msg("status", "s1", 1, "setup", setupState="done", terminalHandle="term_w1")
    stopped = _msg("escalation", "e1", 2, "Worker stopped without reporting", stopReason="finished")
    orca = LaunchOrca(messages=[setup, stopped], show={"state": "ready", "liveness": "live", "terminal": "term_w1"})
    _tick(orca, tmp_path)
    capsys.readouterr()
    assert not _tick(orca, tmp_path).get("acknowledged")
    assert "[lane-wait] #870 ctx_1" in capsys.readouterr().err
    orca.messages.append(_msg("heartbeat", "h1", 3))
    assert _tick(orca, tmp_path)["acknowledged"] is True
    assert "[lane-ack] #870 ctx_1" in capsys.readouterr().err
    orca.messages.clear()
    assert _tick(orca, tmp_path)["acknowledged"] is True
    assert "[lane-wait]" not in capsys.readouterr().err


def test_a_dispatch_persisted_before_request_ids_settles_without_an_acknowledgement(tmp_path, capsys):
    entry = {"dispatch": DISPATCH, "run": "run_1", "terminal": "term_w1", "cwd": "/wt/factory-870", "started": 100}
    orca_workers.record(870, entry, tmp_path / "d.json")
    assert _tick(LaunchOrca(), tmp_path) == entry
    assert "[lane-wait]" not in capsys.readouterr().err
    done = LaunchOrca(messages=[_msg("worker_done", "m1", 3, "built", outcome="succeeded")])
    assert _build(done, tmp_path).run("p", "/wt/factory-870", True) == ""
    assert done.starts() == []


def test_settling_or_forgetting_a_build_removes_its_brief(tmp_path):
    _tick(LaunchOrca(), tmp_path)
    briefs = list(tmp_path.rglob("*.md"))
    assert len(briefs) == 1
    assert briefs[0].stat().st_mode & 0o077 == 0
    orca_workers.forget(870, tmp_path / "d.json")
    assert not list(tmp_path.rglob("*.md"))


def test_later_calls_wait_without_starting_a_second_worker(tmp_path):
    orca = FakeOrca()
    with pytest.raises(BuildInFlight):
        _build(orca, tmp_path).run("p", "/wt", True)
    with pytest.raises(BuildInFlight):
        _build(orca, tmp_path).run("p", "/wt", True)
    assert len(orca.ran("orchestration", "worker-start")) == 1


def test_worker_done_settles_returns_and_forgets_the_dispatch(tmp_path):
    first = _build(FakeOrca(), tmp_path)
    with pytest.raises(BuildInFlight):
        first.run("p", "/wt", True)
    done = _build(FakeOrca([_msg("worker_done", "m1", 3, "built", outcome="succeeded")]), tmp_path)
    assert done.run("p", "/wt", True) == ""
    assert not done.in_flight()
    with pytest.raises(RuntimeError, match="no second worker"):
        done.run("fix", "/wt", True)


def test_worker_done_failed_and_killed_workers_fail_the_build(tmp_path):
    for messages, show, text in (
        ([_msg("worker_done", "m1", 3, "tests red", outcome="failed")], None, "reported failed: tests red"),
        ([], {"state": "failed", "liveness": "exited", "lastError": "Terminal closed by operator request"}, "Terminal closed"),
    ):
        orca_workers.record(870, {"dispatch": DISPATCH}, tmp_path / "d.json")
        with pytest.raises(RuntimeError, match=text):
            _build(FakeOrca(messages, show), tmp_path).run("p", "/wt", True)
        assert not _build(FakeOrca(), tmp_path).in_flight()


def test_a_question_is_announced_and_the_worker_keeps_its_claim(tmp_path, capsys):
    orca_workers.record(870, {"dispatch": DISPATCH}, tmp_path / "d.json")
    ask = _msg("question", "q1", 1, "", question="Which design?")
    notes = []
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=lambda t, b: notes.append(b)).run("p", "/factory-870", True)
    assert "[lane-ask] factory-870 ctx_1: question: Which design?" in capsys.readouterr().err and notes


def test_an_escalation_is_a_question_for_the_orchestrator_until_answered(tmp_path, capsys):
    orca_workers.record(870, {"dispatch": DISPATCH}, tmp_path / "d.json")
    esc = _msg("escalation", "e1", 5, "Worker stopped without reporting")
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([esc]), tmp_path).run("p", "/wt", True)
    assert "escalation: Worker stopped without reporting" in capsys.readouterr().err
    answered = FakeOrca([esc, {**_reply(esc, 6), "thread_id": None}])
    with pytest.raises(BuildInFlight):
        _build(answered, tmp_path).run("p", "/wt", True)
    assert "[lane-ask]" not in capsys.readouterr().err


def test_unanswered_questions_become_pr_body_questions_and_answered_ones_do_not(tmp_path):
    answered = _msg("question", "q1", 1, "", question="Red or blue?")
    open_q = _msg("question", "q2", 2, "", question="Keep the old API?")
    done = _msg("worker_done", "m1", 4, "ok", outcome="succeeded")
    orca_workers.record(870, {"dispatch": DISPATCH}, tmp_path / "d.json")
    build = _build(FakeOrca([done, open_q, answered, _reply(answered, 3)]), tmp_path)
    build.run("p", "/wt", True)
    assert build.questions() == ["Keep the old API?"]


def test_spec_builds_use_the_spec_model(tmp_path):
    seen = []
    build = orca_workers.IssueBuild(
        "anthropic/sonnet", "anthropic/opus", 9, orca=FakeOrca(), state_file=tmp_path / "d.json",
        prepare_lane=lambda cwd, provider, model, thinking: seen.append((provider, model)),
    )
    with pytest.raises(BuildInFlight):
        build.run_spec("p", "/wt", True)
    assert seen == [("anthropic", "opus")]


class FakeState:
    lock_dir = Path(tempfile.mkdtemp(prefix="settle-locks-"))

    def __init__(self, numbers):
        self.numbers, self.forgotten = set(numbers), []

    def dispatches(self):
        return {n: {} for n in self.numbers}

    def forget(self, n):
        self.forgotten.append(n)
        self.numbers.discard(n)

    def settling(self, n):
        return orca_workers._flocked(self.lock_dir / f"settle-{n}.lock", wait=False)


APPROVED = ["plan:approved", "plan:proposed"]


def test_tick_settles_a_claimed_build_before_new_work_and_the_slot_stays_used():
    gh = FakeGitHub()
    ran = []

    def implement(issue):
        ran.append(issue.number)
        if issue.number == 870:
            raise BuildInFlight("ctx_870")
        return 99, True

    gh.seed(870, "held", [*APPROVED, "triage:wip"])
    for n in (871, 872, 873, 874):
        gh.seed(n, f"new {n}", APPROVED)
    report = tick.run_cycle(gh, None, implement, implement_cap=3, dispatch_state=FakeState({870}), tries=1)
    assert ran[0] == 870 and report.building == [(870, "held")]
    assert len(ran) == 3
    assert "triage:wip" in gh.labels(870)


def test_a_dispatched_build_keeps_its_claim_and_is_reported_building_not_failed():
    gh = FakeGitHub()
    gh.seed(870, "new", APPROVED)
    report = tick.run_cycle(gh, None, lambda issue: (_ for _ in ()).throw(BuildInFlight("d")), tries=2)
    assert report.building == [(870, "new")] and not report.failures
    assert "triage:wip" in gh.labels(870)


def test_tick_forgets_a_dispatch_whose_issue_lost_its_claim_and_does_not_recover_a_held_one():
    gh = FakeGitHub()
    gh.seed(870, "held", [*APPROVED, "triage:wip"])
    state = FakeState({870, 555})
    report = tick.run_cycle(
        gh, None, lambda issue: (_ for _ in ()).throw(BuildInFlight("d")), dispatch_state=state, tries=1
    )
    assert state.forgotten == [555] and report.recovered == []
    assert "triage:wip" in gh.labels(870)


def test_every_dispatched_worker_terminal_is_protected_from_the_orphan_reaper(tmp_path):
    state = tmp_path / "d.json"
    orca_workers.record(870, {"dispatch": "ctx_1", "terminal": "term_a"}, state)
    orca_workers.record(871, {"dispatch": "ctx_2"}, state)
    assert orca_workers.live_terminals(state) == frozenset({"term_a"})
    assert orca_workers.live_terminals(tmp_path / "none.json") == frozenset()


def test_a_build_being_settled_elsewhere_is_not_settled_twice(tmp_path):
    state = tmp_path / "d.json"
    with orca_workers.settling(870, state) as first:
        with orca_workers.settling(870, state) as second, orca_workers.settling(871, state) as other:
            assert (first, second, other) == (True, False, True)
    with orca_workers.settling(870, state) as again:
        assert again is True


def test_concurrent_record_and_forget_keep_each_others_entries(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    state = tmp_path / "d.json"
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda n: orca_workers.record(n, {"dispatch": f"ctx_{n}"}, state), range(40)))
        list(pool.map(lambda n: orca_workers.forget(n, state), range(0, 40, 2)))
    assert sorted(orca_workers.dispatches(state)) == list(range(1, 40, 2))


def test_settle_only_settles_the_finished_build_without_classify_recovery_or_new_builds():
    gh, ran = FakeGitHub(), []
    gh.seed(870, "held", [*APPROVED, "triage:wip"])
    gh.seed(871, "new", APPROVED)
    gh.seed(872, "crashed", ["triage:queued", "triage:wip"])

    def implement(issue):
        ran.append(issue.number)
        return 99, True

    report = tick.settle_dispatched(gh, implement, FakeState({870}))
    assert ran == [870] and report.recovered == [] and "triage:wip" in gh.labels(872)
    assert set(gh.labels(871)) == set(APPROVED)


def test_settle_skips_a_build_another_process_is_settling():
    gh, ran = FakeGitHub(), []
    gh.seed(870, "held", [*APPROVED, "triage:wip"])
    state = FakeState({870})
    with state.settling(870):
        tick.settle_dispatched(gh, lambda issue: ran.append(issue.number) or (1, True), state)
        tick.run_cycle(gh, None, lambda issue: ran.append(issue.number) or (1, True), dispatch_state=state, tries=1)
    assert ran == []


def test_settle_runs_while_another_tick_holds_the_lock_and_reaps_nothing(monkeypatch, tmp_path):
    """The drain holds the tick lock for hours; a finished worker's PR must not wait for it, and its live lanes
    must not be reaped by a process that does not own the lock."""
    from contextlib import nullcontext

    from orca_factory import github, orca_pane

    monkeypatch.setenv("FACTORY_WORKERS", "1")
    monkeypatch.setattr(tick, "FACTORY_ORCHESTRATOR", "orca")
    monkeypatch.setattr(tick, "pi_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(tick, "checker_runner", lambda *a, **k: lambda prompt, cwd, write: "")
    monkeypatch.setattr(tick, "planning_checkout", lambda root: nullcontext(root))
    monkeypatch.setattr(tick, "deliver", lambda *a, **k: True)
    monkeypatch.setattr(github, "build_github", lambda: FakeGitHub())
    monkeypatch.setattr(orca_pane, "reap_orphan_sessions", lambda **k: pytest.fail("reaped without the lock"))
    seen = {}
    monkeypatch.setattr(tick, "settle_dispatched", lambda *a, **k: seen.update(k) or tick.CycleReport())
    lock_path = tmp_path / "tick.lock"
    with lock_path.open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        assert tick.main(["--model", "m", "--lock", str(lock_path), "--settle", "--issues", "1055"]) == 0
    assert seen["issue_filter"] == [1055]


def test_settle_flag_needs_worker_mode(monkeypatch):
    monkeypatch.delenv("FACTORY_WORKERS", raising=False)
    with pytest.raises(SystemExit):
        tick.main(["--model", "m", "--settle"])


def test_claim_is_exclusive_per_issue(tmp_path):
    path = tmp_path / "d.json"
    with orca_workers.claim(1, path):
        with orca_workers.claim(1, path) as second:
            assert second is False
        with orca_workers.claim(2, path) as other:
            assert other is True


def test_open_question_notifies_first_then_only_per_cadence_across_ticks(tmp_path, capsys):
    state = tmp_path / "d.json"
    ask = _msg("question", "q1", 1, "", question="Which design?")
    now = [1000.0]
    notes: list[tuple[str, str]] = []
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, clock=lambda: now[0]).run("p", "/factory-870", True)
    orca_workers.record(870, {**orca_workers.dispatches(state)[870]}, state)
    now[0] = 1010
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: now[0]).run("p", "/factory-870", True)
    err = capsys.readouterr().err
    assert "[lane-ask] factory-870 ctx_1: question: Which design? (id=q1)" in err
    assert len(notes) == 1 and "(id=q1)" in notes[0][1]
    now[0] = 1500
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: now[0]).run("p", "/factory-870", True)
    assert len(notes) == 1 and capsys.readouterr().err.count("[lane-ask]") == 1
    now[0] = 2000
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: now[0]).run("p", "/factory-870", True)
    assert len(notes) == 2 and notes[1][0] == "Factory needs you"


def test_still_building_worker_sends_a_cadence_heartbeat(tmp_path):
    now = [1000.0]
    notes: list[tuple[str, str]] = []
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, clock=lambda: now[0]).run("p", "/factory-870", True)
    now[0] = 1500
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: now[0]).run("p", "/factory-870", True)
    assert notes == []
    now[0] = 1950
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: now[0]).run("p", "/factory-870", True)
    assert len(notes) == 1 and notes[0][0] == "Factory still building" and "950s" in notes[0][1]


def test_failed_notification_is_retried_on_the_next_settle_tick(tmp_path):
    state = tmp_path / "d.json"
    orca_workers.record(870, {"dispatch": DISPATCH, "started": 1000.0}, state)
    ask = _msg("question", "q1", 1, "", question="Which design?")
    notes: list[tuple[str, str]] = []

    def broken(title, body):
        raise RuntimeError("mail down")

    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=broken, clock=lambda: 1010.0).run("p", "/factory-870", True)
    assert "notified" not in orca_workers.dispatches(state)[870]
    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: 1020.0).run("p", "/factory-870", True)
    assert len(notes) == 1


def test_failed_heartbeat_is_retried_on_the_next_settle_tick(tmp_path):
    state = tmp_path / "d.json"
    orca_workers.record(870, {"dispatch": DISPATCH, "started": 1000.0}, state)
    notes: list[tuple[str, str]] = []

    def broken(title, body):
        raise RuntimeError("mail down")

    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=broken, clock=lambda: 2000.0).run("p", "/factory-870", True)
    assert "last_checkin" not in orca_workers.dispatches(state)[870]
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: 2010.0).run("p", "/factory-870", True)
    assert [n[0] for n in notes] == ["Factory still building"]


def test_legacy_dispatch_entry_gets_a_baseline_then_a_heartbeat(tmp_path):
    state = tmp_path / "d.json"
    orca_workers.record(870, {"dispatch": DISPATCH}, state)
    notes: list[tuple[str, str]] = []
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: 1000.0).run("p", "/factory-870", True)
    assert orca_workers.dispatches(state)[870]["started"] == 1000.0 and notes == []
    with pytest.raises(BuildInFlight):
        _build(FakeOrca(), tmp_path, notify=lambda t, b: notes.append((t, b)), clock=lambda: 1950.0).run("p", "/factory-870", True)
    assert [n[0] for n in notes] == ["Factory still building"]


def test_failed_worker_notifies_with_the_error(tmp_path):
    orca_workers.record(870, {"dispatch": DISPATCH, "started": 1}, tmp_path / "d.json")
    notes: list[tuple[str, str]] = []
    with pytest.raises(RuntimeError, match="Terminal closed"):
        _build(FakeOrca(show={"state": "failed", "liveness": "exited", "lastError": "Terminal closed"}), tmp_path, notify=lambda t, b: notes.append((t, b))).run("p", "/wt", True)
    assert len(notes) == 1 and notes[0][0] == "Factory needs you" and "Terminal closed" in notes[0][1]


def test_worker_notify_failure_is_logged_and_the_question_still_raises(tmp_path, capsys):
    orca_workers.record(870, {"dispatch": DISPATCH, "started": 1}, tmp_path / "d.json")
    ask = _msg("question", "q1", 1, "", question="Which design?")

    def broken(title, body):
        raise RuntimeError("mail down")

    with pytest.raises(BuildInFlight):
        _build(FakeOrca([ask]), tmp_path, notify=broken).run("p", "/factory-870", True)
    err = capsys.readouterr().err
    assert "[lane-ask] factory-870 ctx_1: question: Which design? (id=q1)" in err
    assert "[notify-failed] Factory needs you: mail down" in err
