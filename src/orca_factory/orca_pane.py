"""Run an agent session in an Orca terminal — the herdr pane's cutover counterpart.

Lanes start through `orca terminal create` running a generated `pi` script (the prompt lives in a temp file
so quoting and argv size never cut it); model and thinking come from the worktree's trusted
`.pi/settings.json`, pi starts with `--approve`, and a resumed build adds `--session <newest jsonl>` to
reuse the previous thread.
"""

from __future__ import annotations

import atexit
import contextlib
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable

from orca_factory import _shared, config, pane, steer

OrcaError = pane.HerdrError
ORCA_CLI, NOTIFY_SLICE, REAP_ACTIVE_WINDOW_S = os.environ.get("ORCA_CLI", "orca-ide"), 600, 300.0
CHECKIN_S = float(os.environ.get("FACTORY_CHECKIN_S", "900"))
ORCA_LANE_ROOT = config.default_orca_root()
ORCA_REPO, FACTORY_LANE = config.default_orca_repo(), os.environ.get("FACTORY_LANE")
_OPEN_SESSIONS: set[str] = set()

orca_json = lambda args: pane._cli_json([ORCA_CLI, *args, "--json"], f"orca {' '.join(args[:2])}", timeout=180, check_ok=True)
_busy = lambda st, elapsed: ("startup" if elapsed < pane.SESSION_STARTUP_S else None) if st is None or not st.started else ("model" if st.awaiting_model else ("background" if st.background else None))

def _close(orca: Callable[[list[str]], dict], handle: str, reason: str) -> None:
    print(f"[close] {handle} {reason}", file=sys.stderr, flush=True)
    orca(["terminal", "close", "--terminal", handle])

def close_open_sessions(orca: Callable[[list[str]], dict] = orca_json) -> None:
    for handle in list(_OPEN_SESSIONS):
        with contextlib.suppress(Exception): _close(orca, handle, "process exiting with the session still open")
        _OPEN_SESSIONS.discard(handle)

atexit.register(close_open_sessions)

def reap_orphan_sessions(orca: Callable[[list[str]], dict] = orca_json, roots: tuple[Path, ...] | None = None, keep: frozenset[str] = frozenset(), active_window_s: float = REAP_ACTIVE_WINDOW_S, notify: Callable[[str, str], None] | None = None) -> list[str]:
    roots, closed = roots or (ORCA_LANE_ROOT,), []
    try: terminals = orca(["terminal", "list"]).get("terminals") or []
    except OrcaError: return closed
    for term in terminals:
        if not isinstance(term, dict) or "\u03c0" not in str(term.get("title") or "") or term.get("handle") in keep: continue
        path = Path(str(term.get("worktreeId") or "").split("::", 1)[-1])
        if not any(root in path.parents for root in roots): continue
        if (quiet_s := time.time() - float(term.get("lastOutputAt") or 0) / 1000) < active_window_s:
            print(f"[reap] spared {term['handle']} in {path.name}: output {quiet_s:.0f}s ago, still working", file=sys.stderr, flush=True)
            continue
        state = pane.session_state(path)
        if state is not None and state.started and not state.awaiting_model and not state.background:
            if pane._session_complete(path):
                why = f"finished without a live supervisor (FACTORY-BUILD-DONE); result not settled: {pane._last_assistant_text(path) or '(no assistant text yet)'}"
                print(f"[lane-exit] {path.name} ok: {why}", file=sys.stderr, flush=True)
                _shared.notify_safely(notify, "Factory lane completed", f"{path.name} ({term['handle']}): {why[:NOTIFY_SLICE]}")
            else:
                why = pane._pending_question(path) or f"idle without FACTORY-BUILD-DONE; last message: {pane._last_assistant_text(path) or '(no assistant text yet)'}"
                print(f"[lane-ask] {path.name} {term['handle']}: {why}", file=sys.stderr, flush=True)
                _shared.notify_safely(notify, "Factory needs you", f"{path.name} ({term['handle']}): {why[:NOTIFY_SLICE]}")
                continue
        with contextlib.suppress(OrcaError):
            _close(orca, term["handle"], f"orphan session in {path.name}: quiet for {quiet_s:.0f}s, reaped at tick start")
            closed.append(term["handle"])
            print(f"[reap] closed orphan session {term['handle']} in {path.name}", file=sys.stderr, flush=True)
    return closed

def _write_lane_model(cwd, provider: str, model_id: str, thinking: str, trust_file: Path | None = None) -> None:
    root, settings = Path(cwd), Path(cwd) / ".pi" / "settings.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    current = json.loads(settings.read_text(encoding="utf-8")) if settings.exists() else {}
    current.update(defaultProvider=provider, defaultModel=model_id, defaultThinkingLevel=thinking)
    settings.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    exclude = Path(subprocess.run(["git", "-C", str(root), "rev-parse", "--git-path", "info/exclude"], capture_output=True, text=True, check=True, timeout=30).stdout.strip())
    exclude = exclude if exclude.is_absolute() else root / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    if ".pi/settings.json" not in existing.splitlines():
        exclude.write_text(existing + ("\n" if existing and not existing.endswith("\n") else "") + ".pi/settings.json\n", encoding="utf-8")
    trust = trust_file or Path.home() / ".pi" / "agent" / "trust.json"
    decisions = json.loads(trust.read_text(encoding="utf-8")) if trust.exists() else {}
    if decisions.get(str(root.resolve())) is not True:
        decisions[str(root.resolve())] = True
        trust.write_text(json.dumps(decisions, indent=2) + "\n", encoding="utf-8")

def _pi_command(cwd, session: Path | None, prompt_text: str) -> str:
    scratch = Path(tempfile.mkdtemp(prefix="factory-lane-"))
    prompt_file = scratch / "prompt.txt"
    prompt_file.write_text(prompt_text, encoding="utf-8")
    args = [shlex.quote(os.environ.get("PI_BIN", "pi")), *(["--session", shlex.quote(str(session))] if session is not None else []), "--approve", "--", f'"$(cat {shlex.quote(str(prompt_file))})"']
    script = scratch / "lane.sh"
    script.write_text("#!/bin/sh\ncd " + shlex.quote(str(cwd)) + " || exit 1\nexec " + " ".join(args) + "\n", encoding="utf-8")
    return f"sh {shlex.quote(str(script))}"

def pane_runner(model: str, *, orca: Callable[[list[str]], dict] = orca_json, notify: Callable[[str, str], None] | None = None, timeout_s: float = 7200, poll_ms: int = 60000, ask_wait_s: float | None = None, prepare_lane: Callable[..., None] | None = None, steward: Callable[[str, object, bool], str] | None = None, thinking: str | None = None, monotonic: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep, checkin_s: float | None = None) -> Callable[..., str]:
    prepare_lane = prepare_lane or _write_lane_model
    if ask_wait_s is None and os.environ.get("FACTORY_ASK_WAIT_S"): ask_wait_s = float(os.environ["FACTORY_ASK_WAIT_S"])
    checkin_s = CHECKIN_S if checkin_s is None else checkin_s
    notify_safely = lambda title, body: _shared.notify_safely(notify, title, body)
    provider, _, model_id = model.partition("/")
    raw_orca = orca
    live: list[str] = []
    def orca(args: list[str]) -> dict:
        result = raw_orca(args)
        if args[:2] == ["terminal", "close"]: _OPEN_SESSIONS.discard(args[3])
        return result
    def _watch_once(prompt: str, cwd, write: bool, deadline: float, resume_prompt: str | None = None) -> str:
        live.clear()
        launched_at, label = time.time(), Path(cwd).name
        try: prepare_lane(cwd, provider, model_id, thinking or pane.THINKING)
        except (OSError, ValueError, subprocess.CalledProcessError) as exc: raise OrcaError(f"could not write the lane's model settings in {cwd}: {exc}") from exc
        session = pane._newest_log(cwd) if resume_prompt is not None else None
        launch = orca(["terminal", "create", "--worktree", f"path:{cwd}", "--title", f"\u03c0 - {label}", "--command", _pi_command(cwd, session, resume_prompt if session is not None else prompt)])
        if not (handle := (launch.get("terminal") or {}).get("handle") or launch.get("handle")): raise OrcaError(f"orca terminal create returned no terminal handle: {launch}")
        _OPEN_SESSIONS.add(handle)
        live.append(handle)
        started, asked_at, last_hold, last_notified, ask_size, last_size, working_polls, stall_checks, write_checked = monotonic(), None, None, None, -1, -1, 0, 0, False
        consulted, sent, sections = set(), set(), {}
        def hold(why: str) -> None:
            nonlocal asked_at, ask_size, deadline, last_hold, last_notified
            now = monotonic()
            if last_hold is not None: deadline += now - last_hold
            last_hold = now
            if asked_at is None:
                asked_at, ask_size, last_notified = now, pane._session_progress(cwd), now
                print(f"[lane-ask] {label} {handle}: {why}", file=sys.stderr, flush=True)
                notify_safely("Factory needs you", f"{label} ({handle}): {why[:NOTIFY_SLICE]}")
            elif ask_wait_s is not None and now - asked_at > ask_wait_s:
                _close(orca, handle, f"question unanswered for {ask_wait_s:.0f}s; failing closed")
                raise RuntimeError(f"agent session {handle} unanswered for {ask_wait_s:.0f}s: {why}")
            elif checkin_s > 0 and now - (last_notified if last_notified is not None else asked_at) >= checkin_s:
                last_notified = now
                waited = int(now - asked_at)
                print(f"[lane-ask] {label} {handle}: still waiting ({waited}s): {why}", file=sys.stderr, flush=True)
                notify_safely("Factory still needs you", f"{label} ({handle}) still waiting after {waited}s: {why[:NOTIFY_SLICE]}")
            sleep(poll_ms / 1000)
        while monotonic() < deadline:
            try: waited = orca(["terminal", "wait", "--terminal", handle, "--for", "tui-idle", "--timeout-ms", str(poll_ms)])
            except OrcaError as exc:
                if not pane._is_timeout(exc): raise
                waited = {}
            show = orca(["terminal", "show", "--terminal", handle])
            write_checked = _shared.check_write_tools(cwd, write, write_checked, pane, notify_safely, lambda: _close(orca, handle, "launched without write tools; failing closed"), "terminal", handle)
            if asked_at is not None and pane._session_progress(cwd) != ask_size: asked_at = last_hold = last_notified = None
            agent_wait = (show.get("terminal") or {}).get("agentWait")
            if bool(agent_wait) and "interactive prompt" in str(agent_wait).lower():
                question = pane._pending_question(cwd)
                if steward is not None and question and question not in consulted and len(sent) < steer.MAX_AUTO_ANSWERS:
                    consulted.add(question)
                    size = pane._session_progress(cwd)
                    decision = steer.decide(steward, question, prompt, cwd)
                    sections[question] = decision.section
                    if pane._session_progress(cwd) != size: continue
                    if decision.answer:
                        try: orca(["terminal", "send", "--terminal", handle, "--text", f"Answer from the approved plan ({decision.section or 'issue'}): {decision.answer}", "--enter"])
                        except OrcaError as exc: print(f"[lane-steer] {label} {handle}: send failed ({exc}); escalating", file=sys.stderr, flush=True)
                        else:
                            sent.add(question); print(f"[lane-steer] {label} {handle}: answered '{question[:120]}' from '{decision.source[:120]}'", file=sys.stderr, flush=True); sleep(poll_ms / 1000); continue
                section = sections.get(question, "")
                hold(f"{question} (plan section: {section})" if question and section else (question or "blocked on an interactive prompt (no question text in the session log)"))
                continue
            busy = "tui"
            if (waited.get("wait") or {}).get("satisfied"):
                if pane._session_complete(cwd, since=launched_at): _close(orca, handle, "build complete (FACTORY-BUILD-DONE seen)"); live.clear(); return ""
                if (busy := _busy(pane.session_state(cwd, since=launched_at), monotonic() - started)) is None:
                    hold(f"idle without FACTORY-BUILD-DONE; last message: {pane._last_assistant_text(cwd) or '(no assistant text yet)'}"); continue
                sleep(poll_ms / 1000)
            working_polls += 1
            if busy == "background": stall_checks = 0
            else: last_size, stall_checks = _shared.check_stall(cwd, working_polls, last_size, stall_checks, pane, notify_safely, lambda sz, sc: _close(orca, handle, f"session log frozen at {sz} bytes for {sc} check-ins; failing closed"), "terminal", handle)
        _OPEN_SESSIONS.discard(handle)
        reason = f"agent session {handle} did not finish within {timeout_s:.0f}s (terminal left open)"
        notify_safely("Factory needs you", f"{label} ({handle}): {reason}")
        raise RuntimeError(reason)
    def close_live(reason: str) -> None:
        for handle in list(live):
            with contextlib.suppress(OrcaError): _close(orca, handle, reason)
            live.remove(handle)
    def run(prompt: str, cwd, write: bool, resume_prompt: str | None = None) -> str:
        deadline = monotonic() + timeout_s
        for attempt in range(2):
            try: return _watch_once(prompt, cwd, write, deadline, resume_prompt)
            except OrcaError as exc:
                if attempt or "terminal_exited" not in str(exc):
                    close_live("failing over to headless; closing the pane session so it cannot race")
                    raise
                print(f"orca terminal closed externally ({exc}); relaunching the lane pane", file=sys.stderr, flush=True)
                notify_safely("Factory lane relaunched", f"{Path(cwd).name}: its terminal was closed externally; the session was relaunched.")
        raise AssertionError("unreachable: the second external close re-raises")
    return run

class OrcaWorktrees:
    def __init__(self, repo_root: Path, orca: Callable[[list[str]], dict] = orca_json, lane: Path | None = None):
        self.repo_root, self.orca, self.lane = repo_root, orca, lane or (Path(FACTORY_LANE) if FACTORY_LANE else repo_root)
    def create(self, branch: str, base: str, number: int) -> Path | None:
        subprocess.run(["git", "branch", "-D", branch], cwd=self.repo_root, capture_output=True, check=False, timeout=60)
        try:
            repo_id, lane_id = self._lane_lineage()
            args = ["worktree", "create", "--name", f"factory-{number}", "--branch", branch, "--base-branch", base, "--setup", "skip", "--issue", str(number)] + (["--repo", f"id:{repo_id}", "--parent-worktree", f"worktree:{lane_id}"] if (repo_id and lane_id) else ["--repo", ORCA_REPO, "--parent-worktree", f"path:{self.lane}"])
            result = self.orca(args)
        except OrcaError as exc: print(f"orca worktree unavailable ({exc}); building in a plain worktree", file=sys.stderr); return None
        wt = result.get("worktree") or {}
        path, actual_branch = wt.get("path"), str(wt.get("branch") or "").removeprefix("refs/heads/")
        if path and actual_branch and actual_branch != branch:
            print(f"orca worktree created suffixed branch {actual_branch!r} instead of {branch!r}; discarding duplicate", file=sys.stderr)
            with contextlib.suppress(OrcaError): self.remove(Path(path))
            return None
        return Path(path) if path else None
    def link_pr(self, path: Path, pr: int) -> None:
        try: self.orca(["worktree", "set", "--worktree", f"path:{path}", "--pr", str(pr)])
        except OrcaError as exc: print(f"orca worktree link unavailable ({exc}); PR #{pr} not linked to {path}", file=sys.stderr)
    def _lane_lineage(self) -> tuple[str | None, str | None]:
        try: data = self.orca(["worktree", "list", "--json"])
        except OrcaError: return None, None
        return next(((w.get("repoId"), w.get("id")) for w in data.get("worktrees") or [] if w.get("path") == str(self.lane)), (None, None))
    def remove(self, path: Path) -> None:
        self.orca(["worktree", "rm", "--worktree", f"path:{path}", "--force"])
