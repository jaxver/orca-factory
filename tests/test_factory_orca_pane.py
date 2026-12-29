"""Tests for the Orca pane backend — the herdr pane tests' cutover counterpart.

The fake transport replaces orca_json at the result-payload level: each factory command returns the
`result` dict Orca would print. Status semantics under test mirror pane.py's: blocked on an
interactive prompt fails closed with the extracted question; idle without the FACTORY-BUILD-DONE
marker is nudged (bounded); a frozen session log fails closed after two check-ins; a timeout leaves
the terminal open for inspection.
"""

from __future__ import annotations

import json
import re
import shlex
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from orca_factory import orca_pane, pane


class FakeOrca:
    def __init__(self, agent_waits, satisfied=None, handle="term_t1"):
        self.calls: list[list[str]] = []
        self.agent_waits = list(agent_waits)
        self.satisfied = list(satisfied or [])
        self.handle = handle

    def __call__(self, args):
        self.calls.append(list(args))
        head = " ".join(args[:2])
        if head == "terminal create":
            return {"terminal": {"handle": self.handle}}
        if head == "terminal wait":
            if self.satisfied:
                return {"wait": {"satisfied": self.satisfied.pop(0), "condition": "tui-idle"}}
            return {"wait": {"satisfied": False, "condition": "tui-idle"}}
        if head == "terminal show":
            wait = self.agent_waits.pop(0) if len(self.agent_waits) > 1 else self.agent_waits[0]
            return {"terminal": {"agentWait": wait or None, "title": "\u03c0 - wt", "connected": True}}
        return {}

    def ran(self, *prefix):
        return [c for c in self.calls if c[: len(prefix)] == list(prefix)]


def _script_body(create):
    command = create[create.index("--command") + 1]
    return Path(shlex.split(command)[1]).read_text(encoding="utf-8")


def _launch_prompt(create):
    prompt_path = re.search(r"\$\(cat ([^)]+)", _script_body(create)).group(1).strip("'")
    return Path(prompt_path).read_text(encoding="utf-8")


def _runner(orca, notes, **kw):
    params = {"notify": lambda title, body: notes.append((title, body)), "prepare_lane": lambda *args: None}
    params.update(kw)
    return orca_pane.pane_runner("local/local", orca=orca, poll_ms=1, **params)


def _msg(role, text="", stop=None):
    """One pi session log line: a user, assistant or toolResult message."""
    message = {"role": role, "content": [{"type": "text", "text": text}]}
    if stop:
        message["stopReason"] = stop
    return json.dumps({"type": "message", "message": message})


def _notice(text):
    """A background-job notification as pi logs it: a custom message that wakes the agent."""
    return json.dumps({"type": "custom_message", "customType": "bash_background", "content": text})


DONE = _msg("assistant", "all green\nFACTORY-BUILD-DONE", stop="stop")


def _plant_done_log(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    d = sessions / "--wt--"
    d.mkdir(parents=True)
    (d / "s.jsonl").write_text('{"message":{"role":"assistant","content":"done\\nFACTORY-BUILD-DONE"}}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)


def test_create_without_a_handle_fails_closed(tmp_path, monkeypatch):
    """A create reply with no steerable handle (older runtime, lost reply) fails closed at launch."""
    notes: list[tuple[str, str]] = []

    class DeadOrca(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {}

    orca = DeadOrca([])
    with pytest.raises(orca_pane.OrcaError) as excinfo:
        _runner(orca, notes)("do the thing", tmp_path, True)
    assert "no terminal handle" in str(excinfo.value)
    assert orca.ran("terminal", "wait") == []


def test_launches_pi_in_the_worktree_and_closes_on_success(tmp_path, monkeypatch, capsys):
    _plant_done_log(tmp_path, monkeypatch)
    orca, notes, prepared = FakeOrca(["none"], satisfied=[True]), [], []
    _runner(orca, notes, prepare_lane=lambda *args: prepared.append(args))("do the thing", "/wt", True)
    create = orca.ran("terminal", "create")[0]
    assert create[create.index("--worktree") + 1] == "path:/wt"
    assert create[create.index("--title") + 1] == "\u03c0 - wt"
    assert _launch_prompt(create) == "do the thing"
    assert orca.ran("agent", "launch") == []
    assert prepared == [("/wt", "local", "local", pane.THINKING)]
    assert orca.ran("terminal", "close") == [["terminal", "close", "--terminal", "term_t1"]]
    assert orca.ran("terminal", "send") == []
    assert any("[close]" in line and "build complete" in line for line in capsys.readouterr().err.splitlines())
    assert notes == []


def test_lane_model_settings_are_written_untracked_and_trusted(tmp_path):
    import json
    import subprocess

    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    trust = tmp_path / "trust.json"
    orca_pane._write_lane_model(tmp_path, "anthropic", "claude-sonnet-5-5", "xhigh", trust_file=trust)
    settings = json.loads((tmp_path / ".pi" / "settings.json").read_text())
    assert settings["defaultProvider"] == "anthropic" and settings["defaultModel"] == "claude-sonnet-5-5"
    status = subprocess.run(["git", "-C", str(tmp_path), "status", "--porcelain"], capture_output=True, text=True).stdout
    assert ".pi" not in status
    assert json.loads(trust.read_text())[str(tmp_path.resolve())] is True


def test_sessions_still_open_at_exit_are_closed(tmp_path):
    """A killed tick must not leave a live agent unsupervised (it raced the #870 resume)."""
    orca = FakeOrca([])
    orca_pane._OPEN_SESSIONS.add("term_leaked")
    orca_pane.close_open_sessions(orca)
    assert orca.ran("terminal", "close") == [["terminal", "close", "--terminal", "term_leaked"]]
    assert not orca_pane._OPEN_SESSIONS


def test_prompt_is_delivered_at_launch_not_via_terminal_send(tmp_path, monkeypatch):
    """The launch command hands the task to the TUI in one hop; `terminal send` stays reserved for nudges."""
    _plant_done_log(tmp_path, monkeypatch)
    orca, notes = FakeOrca(["none"], satisfied=[True]), []
    _runner(orca, notes)("build it", "/wt", True)
    assert orca.ran("terminal", "send") == []



def test_blocked_agent_fails_fast_with_the_session_question(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"x":1}\n{"tool":"ask_user_question","question":"How should T6 proceed?"}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    orca, notes = FakeOrca(["interactive prompt (via title)"]), []
    with pytest.raises(RuntimeError, match=r"unanswered.*How should T6 proceed\?"):
        _runner(orca, notes, ask_wait_s=0)("p", "/wt", True)
    assert len(notes) == 1 and "needs you" in notes[0][0].lower()
    assert orca.ran("terminal", "close")


def test_blocked_agent_without_a_readable_question_still_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(pane, "SESSIONS_ROOT", tmp_path / "absent")
    orca, notes = FakeOrca(["interactive prompt (via title)"]), []
    with pytest.raises(RuntimeError, match="no question text"):
        _runner(orca, notes, ask_wait_s=0)("p", "/wt", True)
    assert orca.ran("terminal", "close")


def test_user_shell_terminal_is_never_read_as_blocked(tmp_path, monkeypatch):
    """Only Orca's agent marker (agentWait) means blocked: 'none' on a busy TUI is just working."""
    _plant_done_log(tmp_path, monkeypatch)
    orca, notes = FakeOrca(["none"], satisfied=[True]), []
    _runner(orca, notes)("p", "/wt", True)
    assert notes == []


def test_timeout_leaves_the_terminal_open_for_inspection_and_fails():
    orca, notes = FakeOrca(["none"]), []
    with pytest.raises(RuntimeError, match="did not finish"):
        _runner(orca, notes, timeout_s=0.05)("p", "/wt", True)
    assert orca.ran("terminal", "close") == []


class _SteeredFakeOrca(FakeOrca):
    """The orchestrator answers the lane-ask: its steer lands in the session log, the agent finishes with the marker."""

    def __init__(self, agent_waits, satisfied, log_path, steer_on_wait):
        super().__init__(agent_waits, satisfied=satisfied)
        self.log_path, self.steer_on_wait, self.waits = log_path, steer_on_wait, 0

    def __call__(self, args):
        if args[:2] == ["terminal", "wait"]:
            self.waits += 1
            if self.waits == self.steer_on_wait:
                with self.log_path.open("a", encoding="utf-8") as handle:
                    handle.write(_msg("user", "orchestrator: yes, finish it") + "\n")
                    handle.write('{"message":{"role":"assistant","content":"done\\nFACTORY-BUILD-DONE"}}\n')
        return super().__call__(args)


def test_idle_without_marker_asks_the_orchestrator_and_resumes_after_a_steer(tmp_path, monkeypatch, capsys):
    """No canned 'continue': the lane surfaces what the model last said and waits for a real steer."""
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Should I also touch the docs?", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    orca = _SteeredFakeOrca(["none"], satisfied=[True] * 20, log_path=log, steer_on_wait=3)
    _runner(orca, [])("p", "/wt", True)
    err = capsys.readouterr().err
    assert err.count("[lane-ask]") == 1
    assert "wt term_t1: idle without FACTORY-BUILD-DONE; last message: Should I also touch the docs?" in err
    assert orca.ran("terminal", "send") == []
    assert orca.ran("terminal", "close")


def test_unanswered_idle_session_is_closed_and_fails_with_the_question(tmp_path, monkeypatch, capsys):
    sessions = tmp_path / "sessions"
    (sessions / "--wt--").mkdir(parents=True)
    (sessions / "--wt--" / "s.jsonl").write_text(_msg("assistant", "stuck", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    orca, notes = FakeOrca(["none"], satisfied=[True] * 5), []
    with pytest.raises(RuntimeError, match="unanswered.*last message: stuck"):
        _runner(orca, notes, ask_wait_s=0)("p", "/wt", True)
    assert orca.ran("terminal", "send") == []
    assert orca.ran("terminal", "close")
    assert "[lane-ask] wt term_t1:" in capsys.readouterr().err


def _ticking_clock(step: float = 1.0):
    ticks = iter(range(10**9))
    return lambda: next(ticks) * step


def _plant_log(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text('{"x":1}\n', encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    return log


def test_frozen_session_log_fails_closed_after_two_check_ins(tmp_path, monkeypatch):
    """The orchestrator checks in every ~15 min; two frozen check-ins kill the brick (same as herdr)."""
    _plant_log(tmp_path, monkeypatch)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 2)
    orca, notes = FakeOrca(["none"]), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(orca, notes, timeout_s=30)("p", "/wt", True)
    assert [n[0] for n in notes] == ["Factory stall warning", "Factory needs you"]
    assert "no progress" in notes[0][1] and "no progress" in notes[1][1]
    assert orca.ran("terminal", "close")


def test_growing_session_log_is_never_flagged_as_stalled(tmp_path, monkeypatch):
    log = _plant_log(tmp_path, monkeypatch)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 1)
    now = iter(range(10_000))
    clock = SimpleNamespace(monotonic=lambda: next(now), time=time.time, sleep=lambda _seconds: None)
    monkeypatch.setattr(orca_pane, "time", clock)

    class Growing(FakeOrca):
        def __call__(self, args):
            if args[:2] == ["terminal", "show"]:
                with log.open("a", encoding="utf-8") as handle:
                    handle.write('{"tick":1}\n')
            return super().__call__(args)

    orca, notes = Growing(["none"]), []
    with pytest.raises(RuntimeError, match="did not finish"):
        _runner(orca, notes, timeout_s=30, monotonic=_ticking_clock(), sleep=lambda seconds: None)("p", "/wt", True)
    assert len(notes) == 1 and "did not finish" in notes[0][1]
    assert len(orca.ran("terminal", "show")) >= 25


def test_launch_failure_raises_the_shared_error_type_so_the_caller_falls_back():
    def broken(args):
        raise orca_pane.OrcaError("orca agent launch: runtime unreachable")

    with pytest.raises(pane.HerdrError):
        _runner(broken, [])("p", "/wt", True)


def test_externally_closed_terminal_relaunches_once_and_completes(tmp_path, monkeypatch, capsys):
    """The Orca app's own client closes lane terminals (daemon.log: cause=operator_close). One
    relaunch with the same prompt keeps the lane visible and steerable; the worktree's commits
    carry the progress, so the relaunched session continues instead of starting over."""
    _plant_done_log(tmp_path, monkeypatch)
    launches = []

    class ClosingOrca:
        def __init__(self):
            self.n = 0
            self.calls = []

        def __call__(self, args):
            self.calls.append(list(args))
            head = " ".join(args[:2])
            if head == "terminal create":
                self.n += 1
                launches.append(self.n)
                return {"terminal": {"handle": f"term_t{self.n}"}}
            if head == "terminal wait":
                if self.n == 1:
                    raise orca_pane.OrcaError("orca terminal wait: terminal_exited")
                return {"wait": {"satisfied": True, "condition": "tui-idle"}}
            if head == "terminal show":
                return {"terminal": {"agentWait": None, "title": "\u03c0 - wt", "connected": True}}
            return {}

        def ran(self, *prefix):
            return [c for c in self.calls if c[: len(prefix)] == list(prefix)]

    orca, notes = ClosingOrca(), []
    _runner(orca, notes)("do the thing", "/wt", True)
    assert launches == [1, 2]
    assert "closed externally" in capsys.readouterr().err
    assert len(notes) == 1 and "relaunched" in notes[0][1].lower()
    assert orca.ran("terminal", "close") == [["terminal", "close", "--terminal", "term_t2"]]


def test_second_external_close_fails_closed_after_one_relaunch(tmp_path, monkeypatch):
    """A client that closes every pane must not pin the build: the second terminal_exited
    re-raises and the caller's headless fallback takes over."""
    monkeypatch.setattr(pane, "SESSIONS_ROOT", tmp_path / "absent")
    launches = []

    class ClosingOrca:
        def __call__(self, args):
            head = " ".join(args[:2])
            if head == "terminal create":
                launches.append(1)
                return {"terminal": {"handle": "term_t"}}
            if head == "terminal wait":
                raise orca_pane.OrcaError("orca terminal wait: terminal_exited")
            return {}

    with pytest.raises(orca_pane.OrcaError, match="terminal_exited"):
        _runner(ClosingOrca(), [])("p", "/wt", True)
    assert len(launches) == 2


def test_other_orca_errors_never_relaunch(tmp_path, monkeypatch):
    """Only an external close relaunches; every other Orca failure goes straight to the fallback."""
    monkeypatch.setattr(pane, "SESSIONS_ROOT", tmp_path / "absent")
    launches = []

    class BrokenOrca:
        def __call__(self, args):
            head = " ".join(args[:2])
            if head == "terminal create":
                launches.append(1)
                return {"terminal": {"handle": "term_t"}}
            if head == "terminal wait":
                raise orca_pane.OrcaError("orca terminal wait: unparsable output 'x'")
            return {}

    with pytest.raises(orca_pane.OrcaError, match="unparsable"):
        _runner(BrokenOrca(), [])("p", "/wt", True)
    assert len(launches) == 1


def test_failing_pane_closes_its_session_before_the_headless_fallback(tmp_path, monkeypatch):
    monkeypatch.setattr(pane, "SESSIONS_ROOT", tmp_path / "absent")
    calls = []

    class BrokenOrca:
        def __call__(self, args):
            calls.append(list(args))
            head = " ".join(args[:2])
            if head == "terminal create":
                return {"terminal": {"handle": "term_t"}}
            if head == "terminal wait":
                raise orca_pane.OrcaError("orca terminal wait: ")
            return {}

    with pytest.raises(orca_pane.OrcaError, match="terminal wait"):
        _runner(BrokenOrca(), [])("p", "/wt", True)
    assert [c for c in calls if c[:2] == ["terminal", "close"]] == [["terminal", "close", "--terminal", "term_t"]]


def test_orca_worktrees_create_nests_under_the_lane_and_returns_the_path(tmp_path):
    calls = []
    lane = Path("/tmp/orca/workspaces/example-repo/Factory")

    def orca(args):
        calls.append(args)
        if args[:2] == ["worktree", "list"]:
            return {"worktrees": [{"id": "repo1::" + str(lane), "repoId": "repo1", "path": str(lane)}]}
        return {"worktree": {"path": "/orca/ws/factory/factory-7"}}

    wts = orca_pane.OrcaWorktrees(tmp_path, orca=orca, lane=lane)
    assert wts.create("factory/7", "origin/main", 7) == Path("/orca/ws/factory/factory-7")
    args = calls[-1]
    assert args[:2] == ["worktree", "create"]
    assert args[args.index("--repo") + 1] == "id:repo1"
    assert args[args.index("--parent-worktree") + 1] == f"worktree:repo1::{lane}"
    assert args[args.index("--branch") + 1] == "factory/7"
    assert args[args.index("--issue") + 1] == "7"



def test_orca_worktrees_default_lane_is_the_checkout_the_tick_runs_in(tmp_path, monkeypatch):
    monkeypatch.setattr(orca_pane, "FACTORY_LANE", None)
    calls = []

    def orca(args):
        calls.append(args)
        if args[:2] == ["worktree", "list"]:
            return {"worktrees": [{"id": "repo1::" + str(tmp_path), "repoId": "repo1", "path": str(tmp_path)}]}
        return {"worktree": {"path": "/orca/ws/factory-7"}}

    orca_pane.OrcaWorktrees(tmp_path, orca=orca).create("factory/7", "origin/main", 7)
    args = calls[-1]
    assert args[args.index("--parent-worktree") + 1] == f"worktree:repo1::{tmp_path}"


def test_orca_worktrees_create_without_a_lane_registration_uses_the_legacy_selectors(tmp_path):
    calls = []

    def orca(args):
        calls.append(args)
        if args[:2] == ["worktree", "list"]:
            return {"worktrees": []}
        return {"worktree": {"path": "/orca/ws/factory-7"}}

    wts = orca_pane.OrcaWorktrees(tmp_path, orca=orca, lane=Path("/lane"))
    assert wts.create("factory/7", "origin/main", 7) == Path("/orca/ws/factory-7")
    args = calls[-1]
    assert args[args.index("--repo") + 1] == orca_pane.ORCA_REPO
    assert args[args.index("--parent-worktree") + 1] == "path:/lane"


def test_orca_worktrees_link_pr_sets_the_pr_number():
    calls = []
    orca_pane.OrcaWorktrees(Path("/repo"), orca=lambda a: calls.append(a) or {}).link_pr(Path("/wt"), 501)
    assert calls == [["worktree", "set", "--worktree", "path:/wt", "--pr", "501"]]


def test_orca_worktrees_link_pr_failure_never_blocks_the_pr(capsys):
    calls = []

    def orca(args):
        calls.append(args)
        raise orca_pane.OrcaError("boom")

    orca_pane.OrcaWorktrees(Path("/repo"), orca=orca).link_pr(Path("/wt"), 501)
    assert calls == [["worktree", "set", "--worktree", "path:/wt", "--pr", "501"]]
    err = capsys.readouterr().err
    assert "boom" in err
    assert "PR #501 not linked" in err


def test_orca_worktrees_create_falls_back_to_none_when_orca_fails(tmp_path):
    def orca(args):
        raise orca_pane.OrcaError("boom")

    assert orca_pane.OrcaWorktrees(tmp_path, orca=orca).create("factory/7", "origin/main", 7) is None


def test_orca_worktrees_remove_uses_the_path_selector(tmp_path):
    calls = []
    orca_pane.OrcaWorktrees(tmp_path, orca=lambda a: calls.append(a) or {}).remove(Path("/orca/ws/factory-7"))
    assert calls == [["worktree", "rm", "--worktree", "path:/orca/ws/factory-7", "--force"]]


class _ScriptedOrca(FakeOrca):
    """Runs scripted session-log edits on the n-th `terminal wait`, as the pi session would write them."""

    def __init__(self, agent_waits, satisfied, script):
        super().__init__(agent_waits, satisfied=satisfied)
        self.script, self.waits = script, 0

    def __call__(self, args):
        if args[:2] == ["terminal", "wait"]:
            self.waits += 1
            step = self.script.get(self.waits)
            if step is not None:
                step()
        return super().__call__(args)


def _session_log(tmp_path, monkeypatch, *lines, name="s.jsonl"):
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / name
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("".join(line + "\n" for line in lines), encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    return log


def _append(log, *lines):
    return lambda: log.open("a", encoding="utf-8").write("".join(line + "\n" for line in lines))


def _now_name(suffix):
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H-%M-%S-") + f"{now.microsecond // 1000:03d}Z_{suffix}.jsonl"


def test_idle_tui_while_the_model_request_is_in_flight_is_not_an_idle_turn(tmp_path, monkeypatch):
    """A 37K-token prompt prefills for ~25 s with nothing logged: the user message is the last entry, the model
    owes a reply, and Orca's tui-idle must not burn the nudges (the third idle used to close the terminal)."""
    log = _session_log(tmp_path, monkeypatch, _msg("user", "Implement the plan"))
    orca = _ScriptedOrca(["none"], satisfied=[True] * 6, script={4: _append(log, DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []
    assert orca.waits == 4


def test_tool_call_awaiting_its_result_is_not_an_idle_turn(tmp_path, monkeypatch):
    log = _session_log(tmp_path, monkeypatch, _msg("user", "go"), _msg("assistant", "running", stop="toolUse"))
    orca = _ScriptedOrca(["none"], satisfied=[True] * 6, script={3: _append(log, DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []


def test_idle_tui_before_pi_has_written_a_message_is_not_an_idle_turn(tmp_path, monkeypatch):
    """pi is idle while it boots: a log with only its header, or no log yet, is a session that has not begun."""
    log = _session_log(tmp_path, monkeypatch, json.dumps({"type": "session", "version": 3}))
    orca = _ScriptedOrca(["none"], satisfied=[True] * 6, script={4: _append(log, _msg("user", "go"), DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []
    sessions = tmp_path / "other"
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)

    def appears():
        (sessions / "--wt--").mkdir(parents=True)
        (sessions / "--wt--" / "s.jsonl").write_text(DONE + "\n", encoding="utf-8")

    orca = _ScriptedOrca(["none"], satisfied=[True] * 6, script={3: appears})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []


def test_an_earlier_sessions_log_in_a_retained_worktree_is_not_this_session(tmp_path, monkeypatch):
    """A resumed build reuses the worktree: its older logs end in an assistant turn without the marker."""
    sessions = tmp_path / "sessions"
    log = _session_log(tmp_path, monkeypatch, _msg("assistant", "yesterday", stop="stop"), name="2020-01-01T00-00-00-000Z_old.jsonl")
    fresh = log.parent / _now_name("new")

    def starts():
        fresh.write_text(_msg("user", "RESUMED BUILD") + "\n", encoding="utf-8")

    orca = _ScriptedOrca(["none"], satisfied=[True] * 8, script={3: starts, 5: _append(fresh, DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []
    assert sessions.exists()


WATCHER_ARMED = _msg("toolResult", 'Job armed: bg-1 ("Wait for wpf suite run"). PID 31. You\'ll be notified when it exits.')
WATCHER_EXITED = _notice("[bash_background:Wait for wpf suite run] (bg-1) exited with code 0. Combined output is in /x.log")


def test_idle_turn_waiting_on_a_ci_watcher_is_neither_nudged_nor_failed(tmp_path, monkeypatch):
    """The model ends its turn 'watcher wakes me on completion': pi wakes it when the job exits. Nudging
    twice and failing (what #870 got) dismantles a build that is only waiting for CI."""
    log = _session_log(tmp_path, monkeypatch, _msg("user", "go"), WATCHER_ARMED, _msg("assistant", "Ending turn; the watcher wakes me.", stop="stop"))
    orca = _ScriptedOrca(
        ["none"], satisfied=[True] * 10, script={5: _append(log, WATCHER_EXITED), 7: _append(log, _msg("assistant", "CI green", stop="stop"), DONE)}
    )
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []
    assert orca.waits == 7


def test_a_monitor_streaming_output_is_still_pending(tmp_path, monkeypatch):
    armed = _msg("toolResult", 'Job armed: bg-2 ("tail the CI log"). Output streaming to /x.log.')
    chunk = _notice("[monitor:tail the CI log] (bg-2) new output:\nstep 3 passed")
    log = _session_log(tmp_path, monkeypatch, _msg("user", "go"), armed, chunk, _msg("assistant", "still running", stop="stop"))
    orca = _ScriptedOrca(["none"], satisfied=[True] * 10, script={4: _append(log, DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.ran("terminal", "send") == []


@pytest.mark.parametrize(
    "ending",
    [
        _notice("[bash_background:w] (bg-1) exited with code 1. Combined output is in /x.log"),
        _notice("[bash_background:w] (bg-1) timed out after 65m. Combined output is in /x.log"),
        _msg("toolResult", 'Stopped bg-1 ("w"). Output remains in /x.log.'),
    ],
)
def test_a_watcher_that_has_ended_no_longer_holds_the_session(tmp_path, monkeypatch, ending):
    _session_log(tmp_path, monkeypatch, _msg("user", "go"), WATCHER_ARMED, ending, _msg("assistant", "gave up waiting", stop="stop"))
    orca = FakeOrca(["none"], satisfied=[True, True, True])
    with pytest.raises(RuntimeError, match="unanswered"):
        _runner(orca, [], ask_wait_s=0)("p", "/wt", True)
    assert orca.ran("terminal", "send") == []


def test_a_session_waiting_on_a_ci_watcher_is_not_flagged_as_stalled(tmp_path, monkeypatch):
    """A watcher can run for an hour with the session log frozen by design; only the overall budget bounds it."""
    _session_log(tmp_path, monkeypatch, _msg("user", "go"), WATCHER_ARMED, _msg("assistant", "Waiting.", stop="stop"))
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 1)
    orca, notes = FakeOrca(["none"], satisfied=[True] * 1000), []
    with pytest.raises(RuntimeError, match="did not finish"):
        _runner(orca, notes, timeout_s=0.2)("p", "/wt", True)
    assert [n[0] for n in notes] == ["Factory needs you"] and "did not finish" in notes[0][1]
    assert orca.ran("terminal", "send") == []


def test_a_model_request_that_never_answers_still_fails_closed(tmp_path, monkeypatch):
    """Waiting through prefill is bounded: a frozen log with the reply still owed is the hung-call brick."""
    _session_log(tmp_path, monkeypatch, _msg("user", "go"))
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 2)
    orca, notes = FakeOrca(["none"], satisfied=[True] * 1000), []
    with pytest.raises(RuntimeError, match="no progress for 2 check-ins"):
        _runner(orca, notes, timeout_s=30)("p", "/wt", True)
    assert [n[0] for n in notes] == ["Factory stall warning", "Factory needs you"] and orca.ran("terminal", "send") == []


def test_a_session_that_never_starts_is_failed_after_the_startup_grace(tmp_path, monkeypatch):
    """No message ever lands (pi died at boot): past the grace the idle is counted again, so it still ends."""
    _session_log(tmp_path, monkeypatch, json.dumps({"type": "session", "version": 3}))
    monkeypatch.setattr(pane, "SESSION_STARTUP_S", 0.05)
    monkeypatch.setattr(pane, "WORKING_CHECK_POLLS", 10**9)
    orca = FakeOrca(["none"], satisfied=[True] * 1000)
    with pytest.raises(RuntimeError, match="unanswered"):
        _runner(orca, [], timeout_s=30, ask_wait_s=0)("p", "/wt", True)


def test_orphan_lane_sessions_are_reaped_but_user_shells_and_other_worktrees_are_not(tmp_path):
    """A SIGKILLed tick leaves its agent running unsupervised (#870); the next tick, holding the lock, closes it."""
    root = tmp_path / "lanes"
    lane = f"repo::{root / 'factory-870'}"
    terminals = [
        {"handle": "term_agent", "title": "\u03c0 - factory-870", "worktreeId": lane},
        {"handle": "term_shell", "title": None, "worktreeId": lane},
        {"handle": "term_other", "title": "\u03c0 - ci-triage", "worktreeId": f"repo::{tmp_path / 'elsewhere'}"},
    ]

    class Listing(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {"terminals": terminals} if args[:2] == ["terminal", "list"] else {}

    orca = Listing([])
    assert orca_pane.reap_orphan_sessions(orca, roots=(root,)) == ["term_agent"]
    assert orca.ran("terminal", "close") == [["terminal", "close", "--terminal", "term_agent"]]


def test_a_session_that_is_still_producing_output_is_spared(tmp_path, monkeypatch, capsys):
    """A tick restart killed four working lanes (exit 143 mid-command, 2026-11-07 19:23Z). Only a quiet one is an orphan."""
    root = tmp_path / "lanes"
    now = 1_800_000_000.0
    monkeypatch.setattr(orca_pane.time, "time", lambda: now)

    def lane(n, quiet_s):
        return {
            "handle": f"term_{n}",
            "title": f"\u03c0 - factory-{n}",
            "worktreeId": f"repo::{root / f'factory-{n}'}",
            "lastOutputAt": int((now - quiet_s) * 1000) if quiet_s is not None else None,
        }

    terminals = [lane(1, 5), lane(2, 299), lane(3, 301), lane(4, None)]

    class Listing(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {"terminals": terminals} if args[:2] == ["terminal", "list"] else {}

    orca = Listing([])
    assert orca_pane.reap_orphan_sessions(orca, roots=(root,)) == ["term_3", "term_4"]
    assert [c[3] for c in orca.ran("terminal", "close")] == ["term_3", "term_4"]
    err = capsys.readouterr().err
    assert "[reap] spared term_1" in err and "[reap] spared term_2" in err and "spared term_3" not in err


def test_a_dispatched_worker_is_not_an_orphan(tmp_path):
    """Workers outlive ticks by design: the reaper of the next tick must leave the ones in the dispatch file."""
    root = tmp_path / "lanes"
    terminals = [{"handle": "term_worker", "title": "\u03c0 - factory-870", "worktreeId": f"repo::{root / 'factory-870'}"}]

    class Listing(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {"terminals": terminals} if args[:2] == ["terminal", "list"] else {}

    orca = Listing([])
    assert orca_pane.reap_orphan_sessions(orca, roots=(root,), keep=frozenset({"term_worker"})) == []
    assert orca.ran("terminal", "close") == []


def test_an_orphaned_idle_lane_is_surfaced_as_lane_ask_instead_of_reaped(tmp_path, monkeypatch, capsys):
    root = tmp_path / "lanes"
    lane_path = root / "factory-870"
    sessions = tmp_path / "sessions"
    log = pane.sessions_dir(lane_path, sessions) / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Which of the two designs?", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    terminals = [{"handle": "term_idle", "title": "\u03c0 - factory-870", "worktreeId": f"repo::{lane_path}"}]

    class Listing(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {"terminals": terminals} if args[:2] == ["terminal", "list"] else {}

    orca, notices = Listing([]), []
    assert orca_pane.reap_orphan_sessions(orca, roots=(root,), notify=lambda t, b: notices.append((t, b))) == []
    assert orca.ran("terminal", "close") == []
    err = capsys.readouterr().err
    assert "[lane-ask] factory-870 term_idle" in err and "Which of the two designs?" in err
    assert notices == [("Factory needs you", "factory-870 (term_idle): idle without FACTORY-BUILD-DONE; last message: Which of the two designs?")]


def test_an_orphaned_completed_lane_is_reported_as_lane_exit_not_silently_closed(tmp_path, monkeypatch, capsys):
    root = tmp_path / "lanes"
    lane_path = root / "factory-870"
    sessions = tmp_path / "sessions"
    log = pane.sessions_dir(lane_path, sessions) / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Done. FACTORY-BUILD-DONE", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    terminals = [{"handle": "term_done", "title": "\u03c0 - factory-870", "worktreeId": f"repo::{lane_path}"}]

    class Listing(FakeOrca):
        def __call__(self, args):
            self.calls.append(list(args))
            return {"terminals": terminals} if args[:2] == ["terminal", "list"] else {}

    orca, notices = Listing([]), []
    assert orca_pane.reap_orphan_sessions(orca, roots=(root,), notify=lambda t, b: notices.append((t, b))) == ["term_done"]
    err = capsys.readouterr().err
    assert "[lane-exit] factory-870 ok:" in err and "FACTORY-BUILD-DONE" in err
    assert notices == [("Factory lane completed", "factory-870 (term_done): finished without a live supervisor (FACTORY-BUILD-DONE); result not settled: Done. FACTORY-BUILD-DONE")]


def test_an_unanswered_ask_is_unbounded_and_does_not_spend_the_build_budget(tmp_path, monkeypatch, capsys):
    """The orchestrator answers if it can, otherwise it escalates to the owner and the lane waits as long as that takes:
    neither the ask wait nor the build deadline closes a held session."""
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Which of the two designs?", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    orca = _SteeredFakeOrca(["none"], satisfied=[True] * 400, log_path=log, steer_on_wait=300)
    _runner(orca, [], timeout_s=0.05)("p", "/wt", True)
    assert capsys.readouterr().err.count("[lane-ask]") == 1
    assert orca.ran("terminal", "close")


PLAN_PROMPT = "Implement the issue.\nApproved plan: Kani proofs are time-boxed to 30 minutes, then skip them and record the gap."
KANI_SOURCE = "Kani proofs are time-boxed to 30 minutes"
BLOCKED = "interactive prompt (via title)"


def _ask(question):
    return json.dumps({"tool": "ask_user_question", "question": question}, separators=(",", ":"))


class _Steward:
    """The read-only steward session: scripted replies, every prompt recorded."""

    def __init__(self, *replies, before=None):
        self.replies, self.prompts, self.before = list(replies), [], before

    def __call__(self, prompt, cwd, write):
        self.prompts.append(prompt)
        if self.before:
            self.before()
        return self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]


def _verdict(answerable=True, section="Approved plan", source=KANI_SOURCE):
    return json.dumps(
        {"answerable": answerable, "answer": "The Kani proofs are time-boxed to 30 minutes", "source": source, "section": section}
    )


class _AnswerableFake(FakeOrca):
    """The lane leaves the blocked state once its prompt is answered; `on_send` edits the session log."""

    def __init__(self, log, on_send=None, **kw):
        super().__init__([BLOCKED], **kw)
        self.log, self.on_send = log, on_send

    def __call__(self, args):
        result = super().__call__(args)
        if args[:2] == ["terminal", "send"]:
            if self.on_send:
                self.on_send(len(self.ran("terminal", "send")))
            else:
                self.agent_waits = ["none"]
                self.satisfied = [True] * 20
                _append(self.log, DONE)()
        return result


def test_blocked_question_answered_from_the_plan_is_sent_and_the_build_continues(tmp_path, monkeypatch, capsys):
    log = _session_log(tmp_path, monkeypatch, _ask("Keep proving Kani?"))
    orca, notes, steward = _AnswerableFake(log), [], _Steward(_verdict())
    assert _runner(orca, notes, steward=steward)(PLAN_PROMPT, "/wt", True) == ""
    assert orca.ran("terminal", "send") == [
        [
            "terminal",
            "send",
            "--terminal",
            "term_t1",
            "--text",
            "Answer from the approved plan (Approved plan): The Kani proofs are time-boxed to 30 minutes",
            "--enter",
        ]
    ]
    assert notes == []
    err = capsys.readouterr().err
    assert "[lane-steer] wt term_t1: answered 'Keep proving Kani?' from '" + KANI_SOURCE in err
    assert "[lane-ask]" not in err
    assert len(steward.prompts) == 1


def test_unanswerable_blocked_question_escalates_with_question_and_plan_section(tmp_path, monkeypatch, capsys):
    question = "Which of the two designs should the cache use? " + "It matters for the budget. " * 12
    _session_log(tmp_path, monkeypatch, _ask(question))
    orca, notes = FakeOrca([BLOCKED]), []
    steward = _Steward(_verdict(answerable=False))
    with pytest.raises(RuntimeError, match=r"unanswered.*Which of the two designs"):
        _runner(orca, notes, ask_wait_s=0, steward=steward)(PLAN_PROMPT, "/wt", True)
    assert orca.ran("terminal", "send") == []
    assert len(question) > 200 and question in notes[0][1] and "plan section: Approved plan" in notes[0][1]
    assert "[lane-ask]" in capsys.readouterr().err


def test_declined_question_is_put_to_the_steward_once(tmp_path, monkeypatch, capsys):
    log = _session_log(tmp_path, monkeypatch, _ask("Which design?"))
    orca = _ScriptedOrca([BLOCKED] * 4 + ["none"], [False] * 4 + [True] * 5, {5: _append(log, DONE)})
    notes, steward = [], _Steward(_verdict(answerable=False))
    _runner(orca, notes, steward=steward)(PLAN_PROMPT, "/wt", True)
    assert len(steward.prompts) == 1
    assert orca.ran("terminal", "send") == []
    assert capsys.readouterr().err.count("[lane-ask]") == 1 and len(notes) == 1


def test_no_second_answer_when_the_session_moved_while_the_steward_ran(tmp_path, monkeypatch, capsys):
    log = _session_log(tmp_path, monkeypatch, _ask("Keep proving Kani?"))
    orca, notes = FakeOrca([BLOCKED, "none"], satisfied=[True] * 5), []
    steward = _Steward(_verdict(), before=_append(log, DONE))
    assert _runner(orca, notes, steward=steward)(PLAN_PROMPT, "/wt", True) == ""
    assert orca.ran("terminal", "send") == []
    assert notes == [] and "[lane-ask]" not in capsys.readouterr().err


def test_answered_question_still_blocking_on_the_next_poll_escalates(tmp_path, monkeypatch, capsys):
    log = _session_log(tmp_path, monkeypatch, _ask("Keep proving Kani?"))
    orca, notes, steward = _AnswerableFake(log, on_send=lambda n: None), [], _Steward(_verdict())
    with pytest.raises(RuntimeError, match=r"unanswered.*Keep proving Kani\?"):
        _runner(orca, notes, ask_wait_s=0, steward=steward)(PLAN_PROMPT, "/wt", True)
    assert len(orca.ran("terminal", "send")) == 1 and len(steward.prompts) == 1
    assert len(notes) == 1 and capsys.readouterr().err.count("[lane-ask]") == 1


def test_auto_answers_are_capped_per_session(tmp_path, monkeypatch):
    from orca_factory import steer

    log = _session_log(tmp_path, monkeypatch, _ask("Question 0?"))
    orca = _AnswerableFake(log, on_send=lambda n: _append(log, _ask(f"Question {n}?"))())
    notes, steward = [], _Steward(_verdict())
    with pytest.raises(RuntimeError, match=rf"unanswered.*Question {steer.MAX_AUTO_ANSWERS}\?"):
        _runner(orca, notes, ask_wait_s=0, steward=steward)(PLAN_PROMPT, "/wt", True)
    assert len(orca.ran("terminal", "send")) == steer.MAX_AUTO_ANSWERS
    assert len(steward.prompts) == steer.MAX_AUTO_ANSWERS and len(notes) == 1


def test_send_failure_falls_back_to_escalation(tmp_path, monkeypatch):
    _session_log(tmp_path, monkeypatch, _ask("Keep proving Kani?"))

    class FailingSend(FakeOrca):
        def __call__(self, args):
            if args[:2] == ["terminal", "send"]:
                raise orca_pane.OrcaError("orca terminal send: terminal gone")
            return super().__call__(args)

    notes = []
    with pytest.raises(RuntimeError, match="unanswered"):
        _runner(FailingSend([BLOCKED]), notes, ask_wait_s=0, steward=_Steward(_verdict()))(PLAN_PROMPT, "/wt", True)
    assert len(notes) == 1


def test_new_session_in_retained_worktree_ignores_prior_sessions_build_done_marker(tmp_path, monkeypatch):
    log = _session_log(tmp_path, monkeypatch, DONE, name="2020-01-01T00-00-00-000Z_old.jsonl")
    fresh = log.parent / _now_name("new")

    def starts():
        fresh.write_text(_msg("user", "fix hook") + "\n", encoding="utf-8")

    orca = _ScriptedOrca(["none"], satisfied=[True] * 8, script={3: starts, 5: _append(fresh, DONE)})
    _runner(orca, [])("p", "/wt", True)
    assert orca.waits == 5


def test_orca_worktrees_create_rejects_and_removes_suffixed_duplicate_branch(tmp_path, capsys):
    calls = []

    def orca(args):
        calls.append(args)
        if args[:2] == ["worktree", "list"]:
            return {"worktrees": []}
        if args[:2] == ["worktree", "create"]:
            return {"worktree": {"path": "/orca/ws/factory-7-2", "branch": "refs/heads/factory/issue-7-2"}}
        return {}

    wts = orca_pane.OrcaWorktrees(tmp_path, orca=orca, lane=Path("/lane"))
    assert wts.create("factory/issue-7", "origin/main", 7) is None
    assert ["worktree", "rm", "--worktree", "path:/orca/ws/factory-7-2", "--force"] in calls
    assert "suffixed branch" in capsys.readouterr().err


def test_default_orca_lane_root_matches_repo_workspaces_directory(monkeypatch):
    import importlib

    monkeypatch.delenv("FACTORY_ORCA_ROOT", raising=False)
    reloaded = importlib.reload(orca_pane)
    try:
        assert reloaded.ORCA_LANE_ROOT == Path.home() / "orca" / "workspaces"
    finally:
        importlib.reload(orca_pane)


def test_resumed_lane_starts_pi_in_the_previous_thread_with_the_continue_prompt(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    d = sessions / "--wt--"
    d.mkdir(parents=True)
    old = d / "2026-01-01T00-00-00-000Z_old.jsonl"
    old.write_text(_msg("assistant", "work so far", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)

    class ResumingOrca(FakeOrca):
        def __call__(self, args):
            result = super().__call__(args)
            if args[:2] == ["terminal", "wait"] and (result.get("wait") or {}).get("satisfied"):
                with old.open("a", encoding="utf-8") as handle:
                    handle.write(DONE + "\n")
            return result

    orca, notes = ResumingOrca(["none"], satisfied=[True], handle="term_r"), []
    assert _runner(orca, notes)("full plan prompt", "/wt", True, resume_prompt="continue here") == ""
    create = orca.ran("terminal", "create")[0]
    body = _script_body(create)
    assert "--session" in body and str(old) in body
    assert _launch_prompt(create) == "continue here"


def test_a_lane_without_a_saved_thread_falls_back_to_the_full_prompt(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions"
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)

    class FreshOrca(FakeOrca):
        def __call__(self, args):
            result = super().__call__(args)
            if args[:2] == ["terminal", "create"]:
                d = sessions / "--wt--"
                d.mkdir(parents=True, exist_ok=True)
                (d / "new.jsonl").write_text(DONE + "\n", encoding="utf-8")
            return result

    orca, notes = FreshOrca(["none"], satisfied=[True]), []
    _runner(orca, notes)("full plan prompt", "/wt", True, resume_prompt="continue here")
    create = orca.ran("terminal", "create")[0]
    assert "--session" not in _script_body(create)
    assert _launch_prompt(create) == "full plan prompt"


def test_held_lane_repeats_a_periodic_checkin_without_a_storm(tmp_path, monkeypatch, capsys):
    """A held question is not one-shot silence: it reminds the orchestrator every CHECKIN_S, not every poll."""
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Which design?", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)
    orca = _SteeredFakeOrca(["none"], satisfied=[True] * 100, log_path=log, steer_on_wait=8)
    notes: list[tuple[str, str]] = []
    _runner(orca, notes, timeout_s=1000, checkin_s=5, monotonic=_ticking_clock(), sleep=lambda _seconds: None)("p", "/wt", True)
    err = capsys.readouterr().err
    assert err.count("[lane-ask]") >= 2 and "still waiting" in err
    assert notes[0][0] == "Factory needs you" and any(t == "Factory still needs you" for t, _ in notes)
    assert len(notes) <= 8


def test_notify_failure_is_explicit_and_never_aborts_the_lane(tmp_path, monkeypatch, capsys):
    sessions = tmp_path / "sessions"
    log = sessions / "--wt--" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(_msg("assistant", "Which design?", stop="stop") + "\n", encoding="utf-8")
    monkeypatch.setattr(pane, "SESSIONS_ROOT", sessions)

    def broken(title, body):
        raise RuntimeError("notifier down")

    with pytest.raises(RuntimeError, match="unanswered.*Which design"):
        _runner(FakeOrca(["none"], satisfied=[True] * 5), [], notify=broken, ask_wait_s=0)("p", "/wt", True)
    err = capsys.readouterr().err
    assert "[lane-ask] wt term_t1:" in err and "[notify-failed] Factory needs you: notifier down" in err
