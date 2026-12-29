"""Shared internal helpers for `orca_factory`."""

from __future__ import annotations

import contextlib
import shutil
import sys
import tempfile
from pathlib import Path


def notify_safely(notify, title: str, body: str) -> bool:
    """A broken notifier must never abort a build lane or hide the event: log the failure to stderr. Returns whether it was delivered."""
    if notify is None:
        return False
    try:
        notify(title, body)
    except (RuntimeError, OSError, ValueError) as exc:
        print(f"[notify-failed] {title}: {exc}", file=sys.stderr, flush=True)
        return False
    return True


def last_comment(gh, number: int, *prefixes: str) -> str | None:
    return next((c for c in reversed(gh.issue_comments(number)) if c.startswith(prefixes)), None)


FACTORY_WRAPPER_MARKER = ".factory-worktree-wrapper"


def mk_worktree(git, repo_root: Path, root: Path, prefix: str, branch: str, base: str | None = None, *, detach: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    wrapper = Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    (wrapper / FACTORY_WRAPPER_MARKER).write_text("factory\n", encoding="utf-8")
    wt = wrapper / "wt"
    args = ["worktree", "add", "--detach", str(wt), base] if detach else (["worktree", "add", str(wt), branch] if base is None else ["worktree", "add", "--force", "-B", branch, str(wt), base])
    git(args, repo_root)
    return wt


def rm_worktree(git, repo_root: Path, worktree: Path, *, managed_root: Path | None = None) -> None:
    with contextlib.suppress(RuntimeError):
        git(["worktree", "remove", "--force", str(worktree)], repo_root)
    if worktree.exists():
        shutil.rmtree(worktree, ignore_errors=True)
    wrapper = worktree.parent
    marker = wrapper / FACTORY_WRAPPER_MARKER
    if not marker.is_file():
        return
    if managed_root is not None:
        resolved_wrapper = wrapper.resolve()
        resolved_root = managed_root.resolve()
        if resolved_wrapper == resolved_root or not resolved_wrapper.is_relative_to(resolved_root):
            return
    with contextlib.suppress(OSError):
        if any(entry != marker for entry in wrapper.iterdir()):
            return
        marker.unlink()
        wrapper.rmdir()


def check_write_tools(cwd, write: bool, write_checked: bool, pane_mod, notify, close_fn, kind: str, target: str) -> bool:
    if not write or write_checked or pane_mod._session_progress(cwd) <= 0:
        return write_checked
    if pane_mod._session_read_only(cwd):
        notify_safely(notify, "Factory needs you", f"The implement session in {kind} {target} launched without write tools.")
        close_fn()
        raise RuntimeError(f"agent session {target} launched without write tools; the build fails closed")
    return True


def check_stall(cwd, working_polls: int, last_size: int, stall_checks: int, pane_mod, notify, close_fn, kind: str, target: str) -> tuple[int, int]:
    if working_polls % pane_mod.WORKING_CHECK_POLLS != 0:
        return last_size, stall_checks
    size = pane_mod._session_progress(cwd)
    stall_checks = stall_checks + 1 if (size >= 0 and size == last_size) else 0
    if stall_checks == 1:
        notify_safely(notify, "Factory stall warning", f"The implement session in {kind} {target} made no progress for one check-in (session log frozen at {size} bytes); failing closed if the next check-in is also frozen.")
    if stall_checks >= 2:
        notify_safely(notify, "Factory needs you", f"The implement session in {kind} {target} made no progress for ~30 min (session log frozen at {size} bytes); failing the build closed.")
        close_fn(size, stall_checks)
        raise RuntimeError(f"agent session {target} made no progress for {stall_checks} check-ins (session log frozen at {size} bytes)")
    return size, stall_checks
