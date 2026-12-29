"""Run agent sessions as supervised Orca workers (`orchestration worker-start`).

A launch is recorded under its own request ID before Orca sees it. After a lost response, recover the original
dispatch with `request-show`. An absent receipt leaves the claim pending because the earlier request may still
have taken effect. The worker's own message acknowledges its brief.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator, NoReturn

from orca_factory import _shared, orca_pane, pane
from orca_factory.implement import BuildInFlight

OrcaError, RUN_OBJECTIVE = orca_pane.OrcaError, "factory builds"
CHECKIN_S, NOTIFY_SLICE = float(os.environ.get("FACTORY_CHECKIN_S", "900")), 600
LAUNCH_ERRORS = (OrcaError, subprocess.TimeoutExpired)
SETTLED_WORKERS = frozenset({"succeeded", "failed", "stopped", "abandoned"})
ACKNOWLEDGEMENTS = frozenset({"question", "heartbeat"})

def state_path() -> Path:
    return Path(os.environ.get("FACTORY_DISPATCH_FILE", str(Path.home() / ".cache" / "factory" / "dispatches.json")))

def dispatches(path: Path | None = None) -> dict[int, dict]:
    try:
        return {int(n): e for n, e in json.loads((path or state_path()).read_text(encoding="utf-8")).items()}
    except (OSError, json.JSONDecodeError):
        return {}

def _write(entries: dict[int, dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=".dispatches-")
    with os.fdopen(handle, "w", encoding="utf-8") as stream:
        json.dump({str(n): e for n, e in entries.items()}, stream, indent=2)
    os.replace(temp, path)

@contextlib.contextmanager
def _flocked(lock_path: Path, *, wait: bool) -> Iterator[bool]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
        except OSError:
            yield False
            return
        yield True

def _lock(number: int | None, kind: str, path: Path | None = None, *, wait: bool = False):
    p = path or state_path()
    return _flocked(p.with_name(f"{p.stem}{f'.{kind}-{number}.lock' if number is not None else '.lock'}"), wait=wait)

settling = lambda number, path=None: _lock(number, "settle", path)
claim = lambda number, path=None: _lock(number, "claim", path)

def record(number: int, entry: dict, path: Path | None = None) -> None:
    path = path or state_path()
    with _lock(None, "", path, wait=True):
        entries = dispatches(path)
        entries[number] = entry
        _write(entries, path)

def live_terminals(path: Path | None = None) -> frozenset[str]:
    return frozenset(e["terminal"] for e in dispatches(path).values() if e.get("terminal"))

def forget(number: int, path: Path | None = None) -> None:
    path = path or state_path()
    with _lock(None, "", path, wait=True):
        entries = dispatches(path)
        if (entry := entries.pop(number, None)) is not None:
            _write(entries, path)
            if (request := entry.get("request")) and isinstance(request, str):
                with contextlib.suppress(ValueError):
                    brief = _worker_brief_path(path, number, request)
                    brief.unlink(missing_ok=True)

def update(number: int, fields: dict, path: Path | None = None) -> None:
    """Merge fields into a live dispatch entry under the dispatch-file lock (no-op after it was forgotten)."""
    path = path or state_path()
    with _lock(None, "", path, wait=True):
        entries = dispatches(path)
        if number in entries:
            entries[number].update(fields)
            _write(entries, path)

def _inbox(orca: Callable[[list[str]], dict]) -> list[dict]:
    messages = orca(["orchestration", "inbox", "--limit", "200", "--full"]).get("messages") or []
    for m in messages:
        if isinstance(payload := m.get("payload"), str):
            try:
                m["payload"] = json.loads(payload)
            except json.JSONDecodeError:
                m["payload"] = {}
    return messages

@dataclass
class WorkerStatus:
    kind: str
    detail: str = ""
    asks: list[tuple[str, str, str]] = field(default_factory=list)
    acknowledged: bool = False

def _unanswered(mine: list[dict], dispatch: str, kinds: tuple[str, ...]) -> list[dict]:
    replies = [m for m in mine if m.get("to_handle") == f"dispatch:{dispatch}"]
    return [m for m in mine if m.get("type") in kinds and not any(r.get("thread_id") == m.get("id") or (m.get("type") == "escalation" and r.get("sequence", 0) > m.get("sequence", 0)) for r in replies)]

def _text(message: dict) -> str:
    payload = message.get("payload") or {}
    return str(payload.get("question") or message.get("body") or message.get("subject") or message.get("type"))

def _mine(orca: Callable[[list[str]], dict], dispatch: str) -> list[dict]:
    return [m for m in _inbox(orca) if (m.get("payload") or {}).get("dispatchId") == dispatch or m.get("to_handle") == f"dispatch:{dispatch}"]

def worker_status(orca: Callable[[list[str]], dict], dispatch: str) -> WorkerStatus:
    mine = _mine(orca, dispatch)
    for m in mine:
        if m.get("type") == "worker_done":
            outcome = (m.get("payload") or {}).get("outcome")
            return WorkerStatus("done", m.get("body") or "") if outcome == "succeeded" else WorkerStatus("failed", f"worker {dispatch} reported {outcome}: {m.get('body') or ''}".strip())
    show = orca(["orchestration", "worker-show", "--dispatch", dispatch])
    if show.get("state") == "failed" or show.get("liveness") == "exited":
        return WorkerStatus("failed", f"worker {dispatch} ended: {show.get('lastError') or show.get('stage')}")
    asks = [(m["id"], m["type"], _text(m)) for m in _unanswered(mine, dispatch, ("question", "escalation"))]
    acknowledged = any(m.get("type") in ACKNOWLEDGEMENTS and (m.get("payload") or {}).get("dispatchId") == dispatch for m in mine)
    return WorkerStatus("asking" if asks else "working", "", asks, acknowledged)

def open_questions(orca: Callable[[list[str]], dict], dispatch: str) -> list[str]:
    return [_text(m) for m in _unanswered(_mine(orca, dispatch), dispatch, ("question",))]

def announce(label: str, dispatch: str, asks, notify=None, seen: set[str] | None = None, *, notified: dict | None = None, now: float | None = None, cadence_s: float | None = None) -> bool:
    """Print every open ask and notify when it is new or the reminder cadence elapsed. Returns whether `notified` changed."""
    now = time.time() if now is None else now
    cadence_s = CHECKIN_S if cadence_s is None else cadence_s
    changed = False
    for mid, kind, text in asks:
        if seen is not None:
            if mid in seen:
                continue
            seen.add(mid)
        print(f"[lane-ask] {label} {dispatch}: {kind}: {text} (id={mid})", file=sys.stderr, flush=True)
        last = notified.get(mid) if notified is not None else None
        if notify and (last is None or cadence_s <= 0 or now - float(last) >= cadence_s):
            delivered = _shared.notify_safely(notify, "Factory needs you", f"{label} ({dispatch}): {kind}: {text[:NOTIFY_SLICE]} (id={mid})")
            if delivered and notified is not None:
                notified[mid] = now
                changed = True
    return changed

def ensure_run(orca: Callable[[list[str]], dict]) -> str:
    for run in orca(["orchestration", "run-list"]).get("runs") or []:
        if run.get("objective") == RUN_OBJECTIVE and not run.get("legacy"):
            with contextlib.suppress(OrcaError):
                orca(["orchestration", "run-use", "--id", run["id"]])
            return run["id"]
    return orca(["orchestration", "run-create", "--objective", RUN_OBJECTIVE])["runId"]

def _requested_dispatch(orca: Callable[[list[str]], dict], request: str) -> tuple[str | None, str | None]:
    shown = orca(["orchestration", "request-show", "--request", request])
    receipt = shown.get("receipt") or {}
    return shown.get("state"), receipt.get("dispatchId") or (receipt.get("accepted") or {}).get("dispatchId")

def _lane_worker(orca: Callable[[list[str]], dict], run_id: str, cwd: str) -> str | None:
    lane = os.path.realpath(cwd)
    for worker in orca(["orchestration", "worker-list", "--run", run_id, "--limit", "100"]).get("workers") or []:
        workspace = str(worker.get("workspace") or "").split("::", 1)[-1]
        if workspace and os.path.realpath(workspace) == lane and worker.get("state") not in SETTLED_WORKERS:
            return str(worker.get("dispatchId"))
    return None

def _worker_brief_path(path: Path, number: int, request: str) -> Path:
    return path.absolute().parent / "briefs" / f"{number}-{uuid.UUID(request)}.md"

class IssueBuild:
    def __init__(self, model: str, spec_model: str, number: int, *, orca: Callable[[list[str]], dict] = orca_pane.orca_json, notify: Callable[[str, str], None] | None = None, state_file: Path | None = None, prepare_lane: Callable[..., None] | None = None, clock: Callable[[], float] = time.time, checkin_s: float | None = None):
        self.models, self.number, self.orca, self.notify, self.state_file = {"build": model, "spec": spec_model}, number, orca, notify, state_file
        self.prepare_lane, self._settled = prepare_lane or orca_pane._write_lane_model, None
        self.clock, self.checkin_s = clock, CHECKIN_S if checkin_s is None else checkin_s

    run = lambda self, prompt, cwd, write: self._step("build", prompt, cwd)
    run_spec = lambda self, prompt, cwd, write: self._step("spec", prompt, cwd)
    entry = lambda self: dispatches(self.state_file).get(self.number)
    in_flight = lambda self: self.entry() is not None
    questions = lambda self: open_questions(self.orca, d) if (d := self._settled or (self.entry() or {}).get("dispatch")) else []

    def _hold(self, entry: dict, label: str, why: str) -> NoReturn:
        request = entry["request"]
        text = f"launch outcome unknown ({why}); not starting another worker. Inspect `orca orchestration request-show --request {request}`; removing triage:wip abandons this launch"
        notified = dict(entry.get("notified") or {})
        if announce(label, f"request {request}", [(request, "launch", text)], self.notify,
                    notified=notified, now=self.clock(), cadence_s=self.checkin_s):
            update(self.number, {"notified": notified}, self.state_file)
        raise BuildInFlight(f"request {request}")

    def _reconcile(self, entry: dict, label: str) -> str | None:
        """Recover the dispatch, or report that Orca has no receipt or unsettled worker for it."""
        try:
            state, dispatch = _requested_dispatch(self.orca, entry["request"])
            if dispatch:
                return dispatch
            if state != "absent":
                why = f"request is {state} without a dispatch"
            elif other := _lane_worker(self.orca, entry["run"], entry["cwd"]):
                why = f"no receipt, but worker {other} is unsettled in this lane"
            else:
                return None
        except LAUNCH_ERRORS as exc:
            why = f"Orca could not be asked: {exc}"
        self._hold(entry, label, why)

    def _adopt(self, entry: dict, label: str, dispatch: str, terminal: str | None) -> dict:
        if terminal is None:
            with contextlib.suppress(*LAUNCH_ERRORS):
                terminal = self.orca(["orchestration", "worker-show", "--dispatch", dispatch]).get("terminal")
        entry = {**entry, "dispatch": dispatch, "terminal": terminal, "started": self.clock()}
        record(self.number, entry, self.state_file)
        print(f"[lane-start] #{self.number} {dispatch} ({label})", file=sys.stderr, flush=True)
        return entry

    def _intend(self, kind: str, prompt: str, cwd) -> dict:
        if not prompt.strip():
            raise OrcaError(f"refusing to launch a worker for #{self.number}: its brief is blank")
        provider, _, model_id = self.models[kind].partition("/")
        try:
            self.prepare_lane(cwd, provider, model_id, pane.THINKING)
        except (OSError, ValueError) as exc:
            raise OrcaError(f"could not write the lane's model settings in {cwd}: {exc}") from exc
        run_id, request = ensure_run(self.orca), str(uuid.uuid4())
        brief = _worker_brief_path(self.state_file or state_path(), self.number, request)
        brief.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(brief, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(prompt.encode("utf-8"))
        entry = {"request": request, "brief": str(brief), "run": run_id, "cwd": str(cwd)}
        record(self.number, entry, self.state_file)
        return entry

    def _launch(self, entry: dict, label: str) -> dict:
        try:
            started = self.orca(["orchestration", "worker-start", "--spec-file", entry["brief"], "--agent", "pi", "--worktree", f"path:{entry['cwd']}", "--run", entry["run"], "--task-title", f"factory {label}", "--retry-request", entry["request"]])
        except LAUNCH_ERRORS as exc:
            if dispatch := self._reconcile(entry, label):
                return self._adopt(entry, label, dispatch, None)
            if isinstance(exc, OrcaError) and str(exc).strip().endswith(": no such worktree"):
                forget(self.number, self.state_file)
                raise
            self._hold(entry, label, str(exc))
        if dispatch := started.get("dispatchId"):
            self._adopt(entry, label, dispatch, started.get("terminal"))
            raise BuildInFlight(dispatch)
        self._hold(entry, label, f"orca worker-start returned no dispatch id: {started}")

    def _step(self, kind: str, prompt: str, cwd) -> str:
        if self._settled is not None:
            raise RuntimeError("the build's worker already reported; no second worker mid-settle")
        label = Path(cwd).name
        if (entry := self.entry()) is None:
            entry = self._launch(self._intend(kind, prompt, cwd), label)
        elif not entry.get("dispatch"):
            found = self._reconcile(entry, label)
            if not found:
                self._hold(entry, label, "Orca has no receipt for the original request")
            entry = self._adopt(entry, label, found, None)
        status = worker_status(self.orca, dispatch := entry["dispatch"])
        if status.kind == "failed":
            _shared.notify_safely(self.notify, "Factory needs you", f"{label} ({dispatch}): worker failed: {status.detail[:NOTIFY_SLICE]}")
            forget(self.number, self.state_file)
            raise RuntimeError(status.detail)
        if status.kind == "done":
            self._settled = dispatch
            forget(self.number, self.state_file)
            return ""
        if entry.get("request") and not entry.get("acknowledged"):
            if status.acknowledged:
                update(self.number, {"acknowledged": True}, self.state_file)
            print(f"[lane-{'ack' if status.acknowledged else 'wait'}] #{self.number} {dispatch} ({label}): brief {'acknowledged by its worker' if status.acknowledged else 'not acknowledged yet'}", file=sys.stderr, flush=True)
        now = self.clock()
        if status.asks:
            notified = dict(entry.get("notified") or {})
            changed = announce(label, dispatch, status.asks, self.notify, notified=notified, now=now, cadence_s=self.checkin_s)
            if changed:
                update(self.number, {"notified": notified, "last_checkin": now}, self.state_file)
        elif status.kind == "working":
            if not entry.get("last_checkin") and not entry.get("started"):
                update(self.number, {"started": now}, self.state_file)
            elif self.checkin_s > 0:
                last = float(entry.get("last_checkin") or entry.get("started"))
                if now - last >= self.checkin_s:
                    started = float(entry.get("started") or last)
                    delivered = _shared.notify_safely(
                        self.notify,
                        "Factory still building",
                        f"{label} ({dispatch}) has been building for {int(now - started)}s without reporting; "
                        f"check `orca orchestration inbox --run {entry.get('run')} --full` and run `tick --settle`.",
                    )
                    if delivered:
                        update(self.number, {"last_checkin": now}, self.state_file)
        raise BuildInFlight(dispatch)
