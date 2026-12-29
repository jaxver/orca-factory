import json
import os
from types import SimpleNamespace

import pytest

from orca_factory import pane


class FakeHerdr:
    """Scripted herdr CLI: `statuses` is the sequence `agent get` reports after the prompt."""

    def __init__(self, statuses, workspace_label="Factory", wait_timeouts=0, initial_timeouts=0):
        self.calls, self.statuses = [], list(statuses)
        self.wait_timeouts, self.initial_timeouts = wait_timeouts, initial_timeouts
        self.label = workspace_label

    def __call__(self, args):
        self.calls.append(list(args))
        head = " ".join(args[:2])
        if head == "workspace list":
            return {
                "workspaces": [{"workspace_id": "wA", "label": "Other"}, {"workspace_id": "wM", "label": self.label}]
            }
        if head == "tab create":
            return {"root_pane": {"pane_id": "wM:p9"}, "tab": {"tab_id": "wM:t9"}}
        if head == "agent wait":
            if "--until" in args:
                if self.initial_timeouts:
                    self.initial_timeouts -= 1
                    raise pane.HerdrError("timeout")
                return {}
            if self.wait_timeouts:
                self.wait_timeouts -= 1
                raise pane.HerdrError("timeout")
            return {}
        if head == "agent get":
            return {"agent": {"agent_status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]}}
        return {}

    def ran(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


def _runner(herdr, notes, **kw):
    return pane.pane_runner(
        "local/local", herdr=herdr, notify=lambda title, body: notes.append((title, body)), poll_ms=1, **kw
    )


def _ticking_clock(step: float = 1.0):
    ticks = iter(range(10**9))
    return lambda: next(ticks) * step


def _plant_done_log(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    d = sessions / "--wt--"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text('{"message":{"role":"assistant","content":"done\\nFACTORY-BUILD-DONE"}}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)


def test_runs_agent_in_a_new_tab_of_the_factory_workspace_and_closes_on_success(tmp_path, monkeypatch):
    """Tabs, not splits: a split of the workspace root squeezes every other pane (#owner report)."""
    _plant_done_log(tmp_path, monkeypatch)
    herdr, notes = FakeHerdr(["working", "idle"]), []
    _runner(herdr, notes)("do the thing", "/wt", True)
    assert [c[3] for c in herdr.ran("agent", "prompt")] == ["do the thing"]
    create = herdr.ran("tab", "create")[0]
    assert "wM" in create and "/wt" in create and "factory-" in " ".join(create)
    start = herdr.ran("agent", "start")[0]
    assert "wM:p9" in start and "pi" in start and "--provider" in start and "local" in start
    assert herdr.ran("agent", "prompt")[0][3] == "do the thing"
    assert herdr.ran("tab", "close") == [["tab", "close", "wM:t9"]]
    assert notes == []


def test_blocked_agent_fails_fast_with_the_session_question(tmp_path, monkeypatch):
    """Unattended runs never hang on an interactive prompt: the question is extracted and the build fails closed."""
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        '{"x":1}\n{"tool":"ask_user_question","question":"How should T6 proceed?"}\n', encoding="utf-8"
    )
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = FakeHerdr(["blocked"]), []
    with pytest.raises(RuntimeError, match=r"How should T6 proceed\?"):
        _runner(herdr, notes)("p", "/wt", True)
    assert len(notes) == 1 and "needs you" in notes[0][0].lower()
    assert herdr.ran("tab", "close")


def test_blocked_agent_without_a_readable_question_still_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(pane, "SESSIONS_ROOT", tmp_path / "absent")
    herdr, notes = FakeHerdr(["blocked"]), []
    with pytest.raises(RuntimeError, match="no question text"):
        _runner(herdr, notes)("p", "/wt", True)
    assert herdr.ran("tab", "close")


def test_timeout_leaves_the_pane_open_for_inspection_and_fails():
    herdr, notes = FakeHerdr(["working"]), []
    with pytest.raises(RuntimeError, match="did not finish"):
        _runner(herdr, notes, timeout_s=0.05)("p", "/wt", True)
    assert herdr.ran("tab", "close") == []


def test_missing_workspace_raises_so_the_caller_can_fall_back():
    herdr = FakeHerdr(["idle"], workspace_label="Nope")
    with pytest.raises(pane.HerdrError, match="workspace"):
        _runner(herdr, [])("p", "/wt", True)


def test_slow_start_timeout_keeps_the_pane_session_in_charge(tmp_path, monkeypatch):
    _plant_done_log(tmp_path, monkeypatch)
    herdr, notes = FakeHerdr(["working", "idle"], initial_timeouts=1), []
    _runner(herdr, notes)("p", "/wt", True)
    assert herdr.ran("tab", "close")
    assert notes == []

class _NudgingFakeHerdr(FakeHerdr):
    """A nudge makes the agent continue: the marker lands in the session log when it finishes."""

    def __init__(self, statuses, log_path):
        super().__init__(statuses)
        self.log_path = log_path

    def __call__(self, args):
        if args[:2] == ["agent", "prompt"] and args[3] == "continue":
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write('{"message":{"role":"assistant","content":"done\\nFACTORY-BUILD-DONE"}}\n')
        return super().__call__(args)


def test_idle_turn_waiting_on_background_work_is_nudged_not_dismantled(tmp_path, monkeypatch):
    """idle also means a turn that ended to wait on background work: nudge, don't kill the build."""
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"x":1}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = _NudgingFakeHerdr(["idle", "working", "idle"], log), []
    _runner(herdr, notes)("p", "/wt", True)
    assert [c[3] for c in herdr.ran("agent", "prompt")] == ["p", "continue"]
    assert herdr.ran("tab", "close")


def test_idle_without_marker_after_two_nudges_fails_closed(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    (sessions / "--wt--").mkdir(parents=True)
    (sessions / "--wt--" / "s.jsonl").write_text('{"x":1}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = FakeHerdr(["idle"]), []
    with pytest.raises(RuntimeError, match="idle without the FACTORY-BUILD-DONE marker"):
        _runner(herdr, notes)("p", "/wt", True)
    assert [c[3] for c in herdr.ran("agent", "prompt")] == ["p", "continue", "continue"]
    assert herdr.ran("tab", "close")

def _plant_growing_log(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"x":1}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    return log


class _FrozenFakeHerdr(FakeHerdr):
    """A session bricked on one tool call: status working forever, log never grows."""

    def __init__(self):
        super().__init__(["working"])


def test_frozen_session_log_fails_closed_after_two_check_ins(tmp_path, monkeypatch):
    """The orchestrator checks in every ~15 min; two frozen check-ins kill the brick (#owner report)."""
    _plant_growing_log(tmp_path, monkeypatch)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 2)
    herdr, notes = _FrozenFakeHerdr(), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(herdr, notes, timeout_s=30)("p", "/wt", True)
    assert [n[0] for n in notes] == ["Factory stall warning", "Factory needs you"]
    assert "no progress" in notes[0][1] and "no progress" in notes[1][1]
    assert herdr.ran("tab", "close")


def test_stall_notifier_failure_does_not_abort_the_lane_early(tmp_path, monkeypatch, capsys):
    _plant_growing_log(tmp_path, monkeypatch)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 2)

    def broken(title, body):
        raise RuntimeError("notifier down")

    runner = pane.pane_runner("local/local", herdr=_FrozenFakeHerdr(), notify=broken, poll_ms=1, timeout_s=30)
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        runner("p", "/wt", True)
    assert "[notify-failed] Factory stall warning: notifier down" in capsys.readouterr().err


def _polls(monkeypatch, module):
    now = iter(range(10_000))
    clock = SimpleNamespace(monotonic=lambda: next(now), sleep=lambda _seconds: None)
    monkeypatch.setattr(module, "time", clock)


def test_growing_session_log_is_never_flagged_as_stalled(tmp_path, monkeypatch):
    log = _plant_growing_log(tmp_path, monkeypatch)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 1)
    _polls(monkeypatch, pane)

    class Growing(_FrozenFakeHerdr):
        def __call__(self, args):
            if args[:2] == ["agent", "get"]:
                with log.open("a", encoding="utf-8") as handle:
                    handle.write('{"tick":1}\n')
            return super().__call__(args)

    herdr, notes = Growing(), []
    with pytest.raises(RuntimeError, match="did not finish"):
        _runner(herdr, notes, timeout_s=30, monotonic=_ticking_clock())("p", "/wt", True)
    assert notes == []
    assert len(herdr.ran("agent", "get")) == 29


def test_marker_in_the_user_prompt_never_completes_a_build(tmp_path, monkeypatch):
    """The implement prompt instructs the model to print FACTORY-BUILD-DONE, so the echoed user turn
    contains the literal from the first log write. #765/#723 never got an assistant turn, yet the
    marker match accepted the empty session and the build failed downstream with 'no commits'."""
    sessions = tmp_path / "sessions"
    (sessions / "--wt--").mkdir(parents=True)
    (sessions / "--wt--" / "s.jsonl").write_text(
        '{"message":{"role":"user","content":"print FACTORY-BUILD-DONE on its own line"}}\n', encoding="utf-8"
    )
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = FakeHerdr(["idle"]), []
    with pytest.raises(RuntimeError, match="idle without the FACTORY-BUILD-DONE marker"):
        _runner(herdr, notes)("p", "/wt", True)
    assert [c[3] for c in herdr.ran("agent", "prompt")] == ["p", "continue", "continue"]


def test_read_only_toolset_fails_closed_with_a_notification(tmp_path, monkeypatch):
    """A pane launch cannot pass a write flag; a session whose toolset lacks write/edit must fail
    closed immediately instead of burning the whole budget producing nothing editable."""
    sessions = tmp_path / "sessions"
    (sessions / "--wt--").mkdir(parents=True)
    (sessions / "--wt--" / "s.jsonl").write_text(
        '{"message":{"role":"system","content":"","sections":{"tools":"- read: r\\n- grep: g\\n- find: f"}}}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = FakeHerdr(["working"]), []
    with pytest.raises(RuntimeError, match="without write tools"):
        _runner(herdr, notes)("p", "/wt", True)
    assert len(notes) == 1 and "without write tools" in notes[0][1]
    assert herdr.ran("tab", "close")


def test_full_toolset_is_never_flagged_read_only(tmp_path, monkeypatch):
    log = _plant_growing_log(tmp_path, monkeypatch)
    with log.open("a", encoding="utf-8") as handle:
        handle.write('{"message":{"role":"system","content":"","sections":{"tools":"- read: r\\n- edit: e\\n- write: w\\n- bash: b"}}}\n')
    herdr, notes = _FrozenFakeHerdr(), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(herdr, notes, timeout_s=30)("p", "/wt", True)
    assert not [n for n in notes if "without write tools" in n[1]]


def test_deferred_toolset_with_codemode_is_not_read_only_evidence(tmp_path, monkeypatch):
    """Pi's deferred-tools prompt lists codemode/tool_search instead of literal - write:/- edit:
    entries; write/edit are reachable through codemode, so this toolset is not read-only
    evidence (seen 2026-11-21: three local lanes failed closed on healthy sessions)."""
    sessions = tmp_path / "sessions"
    (sessions / "--wt--").mkdir(parents=True)
    tools_section = "- codemode: Run JavaScript that calls other tools\n- tool_search: Search for tools"
    entry = json.dumps({"message": {"role": "system", "content": "", "sections": {"tools": tools_section}}})
    (sessions / "--wt--" / "s.jsonl").write_text(entry + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    herdr, notes = _FrozenFakeHerdr(), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(herdr, notes, timeout_s=30)("p", "/wt", True)
    assert not [n for n in notes if "without write tools" in n[1]]


def test_log_without_a_system_toolset_is_not_read_only_evidence(tmp_path, monkeypatch):
    _plant_growing_log(tmp_path, monkeypatch)
    herdr, notes = _FrozenFakeHerdr(), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(herdr, notes, timeout_s=30)("p", "/wt", True)
    assert not [n for n in notes if "without write tools" in n[1]]


def test_session_state_reads_a_resumed_log_whose_filename_predates_the_launch(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    d = sessions / "--wt--"
    d.mkdir(parents=True)
    log = d / "2026-01-01T00-00-00-000Z_old.jsonl"
    log.write_text(json.dumps({"message": {"role": "assistant", "stopReason": "stop", "content": "done"}}) + "\n")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    since = log.stat().st_mtime + 100
    assert pane.session_state("/wt", since=since) is None
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"message": {"role": "user", "content": "continue"}}) + "\n")
    os.utime(log, (since + 1, since + 1))
    state = pane.session_state("/wt", since=since)
    assert state is not None and state.started and state.awaiting_model
