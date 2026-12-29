"""Run an agent session in a visible herdr pane so the maintainer can watch escalations."""

from __future__ import annotations

import calendar
import json
import os
import re
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator

from orca_factory import _shared

DEFAULT_WORKSPACE, THINKING, AGENT_NAME_PREFIX = "Factory", "high", "factory-"
SESSIONS_ROOT, SESSION_STARTUP_S, WORKING_CHECK_POLLS = Path.home() / ".pi" / "agent" / "sessions", 120, 15
_LOG_STARTED = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d)-(\d{3})Z_")
_JOB_ARMED, _JOB_STOPPED = re.compile(r"^Job armed: (bg-\d+)"), re.compile(r"^Stopped (bg-\d+)")
_JOB_NOTICE = re.compile(r"^\[(?:bash_background|monitor)[^\n]*?\] \((bg-\d+)\) (exited|timed out|new output)")

class HerdrError(RuntimeError):
    pass

def _cli_json(cmd: list[str], label: str, *, timeout: int | None = None, check_ok: bool = False) -> dict:
    result = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=timeout)
    try: data = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc: raise HerdrError(f"{label}: unparsable output {result.stdout[:200]!r}") from exc
    if result.returncode != 0 or (check_ok and data.get("ok") is False) or "error" in data:
        error = data.get("error") or {}
        raise HerdrError(f"{label}: {error.get('message') or error.get('code') or result.stderr.strip()}")
    return data.get("result", {})

herdr_json = lambda args: _cli_json(["herdr", *args], f"herdr {' '.join(args[:2])}")
_is_timeout = lambda error: "timeout" in str(error).lower()

def sessions_dir(cwd, root: Path | None = None) -> Path:
    return (root or SESSIONS_ROOT) / ("--" + str(cwd).strip("/").replace("/", "-") + "--")

def _newest_log(cwd, root: Path | None = None, since: float | None = None) -> Path | None:
    directory = sessions_dir(cwd, root)
    try: return max((p for p in directory.glob("*.jsonl") if since is None or (_log_start_time(p) or since) >= since - 5 or p.stat().st_mtime >= since), key=lambda p: p.stat().st_mtime)
    except (OSError, ValueError): return None

def _log_tail(cwd, root: Path | None = None, limit: int = 200_000, since: float | None = None) -> str:
    if (newest := _newest_log(cwd, root, since=since)) is None: return ""
    try: return newest.read_text(encoding="utf-8", errors="replace")[-limit:]
    except OSError: return ""

def _iter_entries(text: str) -> Iterator[dict]:
    for line in text.splitlines():
        try:
            if isinstance(entry := json.loads(line), dict): yield entry
        except json.JSONDecodeError: continue

_entry_text = lambda c: c if isinstance(c, str) else ("".join(p.get("text", "") for p in c if isinstance(p, dict)) if isinstance(c, list) else "")

def _assistant_texts(entry: dict) -> list[str]:
    if (msg := entry.get("message") or {}).get("role") != "assistant": return []
    c = msg.get("content")
    return [c] if isinstance(c, str) else ([p.get("text", "") for p in c if isinstance(p, dict)] if isinstance(c, list) else [])

def _session_complete(cwd, root: Path | None = None, since: float | None = None) -> bool:
    return any("FACTORY-BUILD-DONE" in t for e in _iter_entries(_log_tail(cwd, root, since=since)) for t in _assistant_texts(e))

def _last_assistant_text(cwd, root: Path | None = None, limit: int = 600) -> str:
    last = ""
    for e in _iter_entries(_log_tail(cwd, root)):
        if text := " ".join(t for t in _assistant_texts(e) if t).strip(): last = text
    return " ".join(last.split())[:limit]

def _session_read_only(cwd, root: Path | None = None) -> bool:
    for e in _iter_entries(_log_tail(cwd, root)):
        if (msg := e.get("message") or {}).get("role") == "system" and (tools := (msg.get("sections") or {}).get("tools") or "").strip():
            return not ("- write:" in tools or "- edit:" in tools or "- codemode:" in tools)
    return False

def _session_progress(cwd, root: Path | None = None) -> int:
    if (newest := _newest_log(cwd, root)) is None: return -1
    try: return newest.stat().st_size
    except OSError: return -1

@dataclass(frozen=True)
class SessionState:
    started: bool
    awaiting_model: bool
    background: tuple[str, ...]

def _log_start_time(path: Path) -> float | None:
    if not (found := _LOG_STARTED.match(path.name)): return None
    try: return calendar.timegm(time.strptime(found.group(1), "%Y-%m-%dT%H-%M-%S")) + int(found.group(2)) / 1000
    except ValueError: return None

def session_state(cwd, root: Path | None = None, since: float | None = None) -> SessionState | None:
    if (newest := _newest_log(cwd, root, since=since)) is None: return None
    try: text = newest.read_text(encoding="utf-8", errors="replace")
    except OSError: return None
    started, awaiting, armed, ended = False, False, [], set()
    for entry in _iter_entries(text):
        if isinstance(msg := entry.get("message"), dict):
            role, content = msg.get("role"), _entry_text(msg.get("content"))
            if role == "system": continue
            started, awaiting = True, role in ("user", "toolResult") or (role == "assistant" and msg.get("stopReason") == "toolUse")
            if role == "toolResult":
                if job := _JOB_ARMED.match(content): armed.append(job.group(1))
                elif job := _JOB_STOPPED.match(content): ended.add(job.group(1))
        elif entry.get("type") == "custom_message" and (notice := _JOB_NOTICE.match(_entry_text(entry.get("content")))):
            awaiting = True
            if notice.group(2) != "new output": ended.add(notice.group(1))
    return SessionState(started, awaiting, tuple(j for j in dict.fromkeys(armed) if j not in ended))

def _pending_question(cwd, root: Path | None = None) -> str:
    tail = _log_tail(cwd, root)
    if not (found := re.findall(r'"question":"((?:[^"\\]|\\.)*)"', tail) if tail else []): return ""
    try: return json.loads(f'"{found[-1]}"')
    except json.JSONDecodeError: return found[-1]

def _workspace_id(herdr, label: str) -> str:
    if (match := next((w for w in herdr(["workspace", "list"]).get("workspaces", []) if w.get("label") == label), None)) is None:
        raise HerdrError(f"herdr workspace {label!r} not found; open the factory worktree in herdr")
    return match["workspace_id"]

def pane_runner(model: str, *, herdr: Callable[[list[str]], dict] = herdr_json, notify: Callable[[str, str], None] | None = None, workspace_label: str | None = None, timeout_s: float = 7200, poll_ms: int = 60000, monotonic: Callable[[], float] = time.monotonic) -> Callable[..., str]:
    provider, _, model_id = model.partition("/")
    label, this = workspace_label or os.environ.get("FACTORY_WORKSPACE", DEFAULT_WORKSPACE), sys.modules[__name__]
    def run(prompt: str, cwd, write: bool, resume_prompt: str | None = None) -> str:
        ws_id, session = _workspace_id(herdr, label), _newest_log(cwd) if resume_prompt is not None else None
        created = herdr(["tab", "create", "--workspace", ws_id, "--cwd", str(cwd), "--label", f"{AGENT_NAME_PREFIX}{uuid.uuid4().hex[:8]}", "--no-focus"])
        pane_id, tab_id = (created.get("root_pane") or {}).get("pane_id"), (created.get("tab") or {}).get("tab_id")
        name = f"{AGENT_NAME_PREFIX}{uuid.uuid4().hex[:8]}"
        herdr(["agent", "start", name, "--kind", "pi", "--pane", pane_id, "--", "--provider", provider, "--model", model_id, "--thinking", THINKING, "--approve", *(["--session", str(session)] if session is not None else [])])
        herdr(["agent", "prompt", name, resume_prompt if session is not None else prompt])
        try: herdr(["agent", "wait", name, "--until", "working", "--until", "blocked", "--timeout", "15000"])
        except HerdrError as exc:
            if not _is_timeout(exc): raise
        deadline, nudges, working_polls, stall_checks, last_size, write_checked = monotonic() + timeout_s, 0, 0, 0, -1, False
        while monotonic() < deadline:
            try: herdr(["agent", "wait", name, "--timeout", str(poll_ms)])
            except HerdrError as exc:
                if not _is_timeout(exc): raise
            status = herdr(["agent", "get", name]).get("agent", {}).get("agent_status")
            write_checked = _shared.check_write_tools(cwd, write, write_checked, this, notify, lambda: herdr(["tab", "close", tab_id]), "tab", tab_id)
            if status == "working":
                working_polls += 1
                last_size, stall_checks = _shared.check_stall(cwd, working_polls, last_size, stall_checks, this, notify, lambda _s, _c: herdr(["tab", "close", tab_id]), "tab", tab_id)
            if status in ("idle", "done"):
                if _session_complete(cwd): herdr(["tab", "close", tab_id]); return ""
                if nudges < 2:
                    nudges += 1
                    herdr(["agent", "prompt", name, "continue"])
                    try: herdr(["agent", "wait", name, "--until", "working", "--timeout", "15000"])
                    except HerdrError as exc:
                        if not _is_timeout(exc): raise
                    continue
                herdr(["tab", "close", tab_id])
                raise RuntimeError(f"agent session {name} went idle without the FACTORY-BUILD-DONE marker after {nudges} nudges")
            if status == "blocked":
                if notify: notify("Factory needs you", f"The implement session in tab {tab_id} is blocked on a question.")
                question = _pending_question(cwd)
                herdr(["tab", "close", tab_id])
                raise RuntimeError(f"agent session {name} is blocked on an interactive prompt; the build fails closed" + (f" — {question}" if question else " (no question text found in its session log)"))
        raise RuntimeError(f"agent session {name} did not finish within {timeout_s:.0f}s (pane {pane_id} left open)")
    return run
