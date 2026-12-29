"""Lease-based stale worktree and overlay mount reaper for `orca_factory`."""

from __future__ import annotations

import contextlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

LEASE_FILENAME = ".factory-lease.json"
_MAX_PID = 2**31 - 1
_OCTAL_ESCAPE_RE = re.compile(r"\\([0-7]{3})")


@dataclass(frozen=True)
class WorktreeLease:
    pid: int
    started_at: float
    issue: int
    branch: str


@dataclass(frozen=True)
class ReapReport:
    unmounted: tuple[str, ...]
    removed: tuple[str, ...]
    skipped_live: tuple[str, ...]
    errors: tuple[str, ...]


def write_lease(
    worktree_dir: Path,
    *,
    issue: int,
    branch: str,
    pid: int | None = None,
    started_at: float | None = None,
) -> Path:
    worktree_dir.mkdir(parents=True, exist_ok=True)
    lease_path = worktree_dir / LEASE_FILENAME
    payload = {
        "pid": os.getpid() if pid is None else pid,
        "started_at": time.time() if started_at is None else started_at,
        "issue": issue,
        "branch": branch,
    }
    encoded = (json.dumps(payload, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".factory-lease.", suffix=".tmp", dir=worktree_dir)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, lease_path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return lease_path


def read_lease(worktree_dir: Path) -> WorktreeLease | None:
    lease_path = worktree_dir / LEASE_FILENAME
    if not lease_path.is_file():
        return None
    try:
        data = json.loads(lease_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    pid = data.get("pid")
    started_at = data.get("started_at")
    issue = data.get("issue")
    branch = data.get("branch")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if isinstance(started_at, bool) or not isinstance(started_at, (int, float)):
        return None
    try:
        started_at = float(started_at)
    except OverflowError:
        return None
    if not math.isfinite(started_at):
        return None
    if pid > _MAX_PID:
        return None
    if isinstance(issue, bool) or not isinstance(issue, int):
        return None
    if not isinstance(branch, str):
        return None
    return WorktreeLease(pid=pid, started_at=float(started_at), issue=issue, branch=branch)


def is_pid_alive(pid: int) -> bool:
    if isinstance(pid, bool) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except (ProcessLookupError, OverflowError):
        return False
    except PermissionError:
        return True
    return True


def _default_run(cmd: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(cmd), capture_output=True, text=True, check=False, timeout=60)


def _unescape_mount_path(raw: str) -> str:
    return _OCTAL_ESCAPE_RE.sub(lambda match: chr(int(match.group(1), 8)), raw)


def _default_read_mounts() -> list[str]:
    try:
        text = Path("/proc/mounts").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    mounts: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mounts.append(_unescape_mount_path(parts[1]))
    return mounts


def _has_uncommitted_work(
    wt_dir: Path,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
) -> bool:
    try:
        result = run(["git", "-C", str(wt_dir), "status", "--porcelain"])
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode == 0 and bool((result.stdout or "").strip())


def _is_strictly_inside(path: Path, root: Path) -> bool:
    resolved = path.resolve()
    return resolved != root and resolved.is_relative_to(root)


def _is_same_or_under(path: Path, base: Path) -> bool:
    return path == base or path.is_relative_to(base)


def _list_registered_worktrees(
    repo_root: Path,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    errors: list[str],
) -> list[Path]:
    cmd = ["git", "-C", str(repo_root), "worktree", "list", "--porcelain"]
    try:
        result = run(cmd)
    except (OSError, subprocess.SubprocessError) as exc:
        errors.append(f"git worktree list failed: {exc}")
        return []
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        errors.append(f"git worktree list failed: {detail}" if detail else "git worktree list failed")
        return []
    paths: list[Path] = []
    for line in (result.stdout or "").splitlines():
        if line.startswith("worktree "):
            raw = line.removeprefix("worktree ").strip()
            if raw:
                paths.append(Path(raw).resolve())
    return paths


def _matching_mounts(entry: Path, mounts: Sequence[str]) -> list[Path]:
    matched: list[Path] = []
    seen: set[Path] = set()
    for raw in mounts:
        mount_path = Path(raw).resolve()
        if mount_path in seen:
            continue
        if _is_same_or_under(mount_path, entry):
            seen.add(mount_path)
            matched.append(mount_path)
    matched.sort(key=lambda path: len(path.parts), reverse=True)
    return matched


def _unmount_entry(
    entry: Path,
    root_resolved: Path,
    mounts: Sequence[str],
    *,
    dry_run: bool,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    unmounted: list[str],
    errors: list[str],
) -> bool:
    failed = False
    for mount_path in _matching_mounts(entry, mounts):
        if not _is_strictly_inside(mount_path, root_resolved):
            errors.append(f"refused unmount outside root: {mount_path}")
            failed = True
            continue
        if dry_run:
            unmounted.append(str(mount_path))
            continue
        try:
            result = run(["fusermount3", "-uz", str(mount_path)])
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"fusermount3 failed for {mount_path}: {exc}")
            failed = True
            continue
        if result.returncode != 0:
            detail = (result.stderr or "").strip()
            errors.append(
                f"fusermount3 failed for {mount_path}: {detail}" if detail else f"fusermount3 failed for {mount_path}"
            )
            failed = True
            continue
        unmounted.append(str(mount_path))
    return not failed


def _remove_registered_worktrees(
    entry: Path,
    root_resolved: Path,
    repo_root: Path,
    registered: Sequence[Path],
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
) -> None:
    targets = (entry, entry / "wt")
    for wt_path in registered:
        if wt_path not in targets:
            continue
        if not _is_strictly_inside(wt_path, root_resolved):
            continue
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            run(["git", "-C", str(repo_root), "worktree", "unlock", str(wt_path)])
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            run(["git", "-C", str(repo_root), "worktree", "remove", "--force", str(wt_path)])


def reap_stale_worktrees(
    worktrees_root: Path,
    repo_root: Path,
    *,
    max_age_seconds: int = 86400,
    dry_run: bool = False,
    run: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] = _default_run,
    read_mounts: Callable[[], Sequence[str]] = _default_read_mounts,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    now: float | None = None,
) -> ReapReport:
    if not worktrees_root.exists():
        return ReapReport(unmounted=(), removed=(), skipped_live=(), errors=())

    root_resolved = worktrees_root.resolve()
    current_time = time.time() if now is None else now
    unmounted: list[str] = []
    removed: list[str] = []
    skipped_live: list[str] = []
    errors: list[str] = []

    mounts = list(read_mounts())
    registered = _list_registered_worktrees(repo_root, run, errors)

    for entry in sorted(root_resolved.iterdir()):
        if entry.is_symlink():
            if not _is_strictly_inside(entry, root_resolved):
                errors.append(f"refused path outside root: {entry}")
            continue
        if not entry.is_dir():
            continue
        resolved_entry = entry.resolve()
        if not _is_strictly_inside(resolved_entry, root_resolved):
            errors.append(f"refused path outside root: {entry}")
            continue

        lease = read_lease(resolved_entry)
        if lease is not None:
            if pid_alive(lease.pid):
                skipped_live.append(str(resolved_entry))
                continue
        else:
            try:
                mtime = resolved_entry.stat().st_mtime
            except FileNotFoundError:
                continue
            except OSError as exc:
                errors.append(f"stat failed for {resolved_entry}: {exc}")
                continue
            if current_time - mtime < max_age_seconds:
                skipped_live.append(str(resolved_entry))
                continue
            wt_dir = resolved_entry / "wt"
            if wt_dir.is_dir() and _has_uncommitted_work(wt_dir, run):
                skipped_live.append(str(resolved_entry))
                continue

        if not _unmount_entry(
            resolved_entry,
            root_resolved,
            mounts,
            dry_run=dry_run,
            run=run,
            unmounted=unmounted,
            errors=errors,
        ):
            continue

        if dry_run:
            removed.append(str(resolved_entry))
            continue

        _remove_registered_worktrees(resolved_entry, root_resolved, repo_root, registered, run)

        if resolved_entry.exists():
            try:
                shutil.rmtree(resolved_entry)
            except OSError as exc:
                errors.append(f"rmtree failed for {resolved_entry}: {exc}")
                continue
        removed.append(str(resolved_entry))

    if not dry_run:
        try:
            prune_res = run(["git", "-C", str(repo_root), "worktree", "prune"])
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"git worktree prune failed: {exc}")
        else:
            if prune_res.returncode != 0:
                detail = (prune_res.stderr or "").strip()
                errors.append(f"git worktree prune failed: {detail}" if detail else "git worktree prune failed")

    return ReapReport(
        unmounted=tuple(unmounted),
        removed=tuple(removed),
        skipped_live=tuple(skipped_live),
        errors=tuple(errors),
    )
