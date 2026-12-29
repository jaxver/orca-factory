"""Overlap-aware dispatch and pre-push sync helpers for the software factory."""

from __future__ import annotations

import os
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from orca_factory import config, labels, plan


def normalize_repo_path(path: str) -> str:
    normalized = path.strip().replace("\\\\", "/").replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized

CONTRACT_TRIGGER_PREFIXES = config.default_shared_prefixes()

CommandRunner = Callable[[Sequence[str], Path], tuple[int, str, str]]


@dataclass(frozen=True)
class SyncResult:
    ok: bool
    conflicted: bool = False
    contracts_regenerated: bool = False
    changed_files: tuple[str, ...] = ()
    detail: str = ""


def _error_detail(stdout: str, stderr: str, fallback: str) -> str:
    return (stderr or stdout).strip() or fallback


def _default_run(cmd: Sequence[str], cwd: Path) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            list(cmd),
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=180,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return 124, "", str(exc)
    return proc.returncode, proc.stdout, proc.stderr


def planned_files_for(gh: Any, issue_number: int) -> set[str]:
    """Return normalized repo-relative paths from the latest plan comment on an issue."""
    for comment in reversed(gh.issue_comments(issue_number)):
        if isinstance(comment, str) and comment.startswith(labels.PLAN_COMMENT_PREFIX):
            return {
                normalized
                for path in plan.comment_paths(comment)
                if (normalized := normalize_repo_path(path)) and normalized not in plan.OVERLAP_IGNORED
            }
    return set()


def select_non_overlapping(
    candidates: Sequence[Any],
    *,
    in_flight_files: Mapping[int, set[str]],
    candidate_files: Mapping[int, set[str]],
    cap: int,
) -> list[Any]:
    """Select candidates in priority order without overlapping in-flight or earlier files."""
    if cap <= 0:
        return []
    reserved: set[str] = set().union(*in_flight_files.values()) if in_flight_files else set()
    selected: list[Any] = []
    for candidate in candidates:
        if len(selected) >= cap:
            break
        files = set(candidate_files.get(candidate.number, ()))
        if files and files & reserved:
            continue
        selected.append(candidate)
        reserved.update(files)
    return selected


def pre_push_sync(
    worktree_dir: Path,
    *,
    base: str = "origin/main",
    run: CommandRunner | None = None,
) -> SyncResult:
    """Fetch and merge base into worktree_dir, aborting on conflict and regenerating contracts if needed."""
    runner = run or _default_run
    remote, sep, branch = base.partition("/")
    if not sep:
        remote, branch = "origin", base

    fetch_rc, fetch_out, fetch_err = runner(["git", "fetch", remote, branch], worktree_dir)
    if fetch_rc != 0:
        return SyncResult(ok=False, detail=_error_detail(fetch_out, fetch_err, "git fetch failed"))

    merge_rc, merge_out, merge_err = runner(["git", "merge", "--no-edit", base], worktree_dir)
    if merge_rc != 0:
        abort_rc, abort_out, abort_err = runner(["git", "merge", "--abort"], worktree_dir)
        detail = _error_detail(merge_out, merge_err, "git merge failed")
        if abort_rc != 0:
            detail = f"{detail}\ngit merge --abort failed: {_error_detail(abort_out, abort_err, 'unknown error')}"
        return SyncResult(
            ok=False,
            conflicted="CONFLICT" in merge_out,
            detail=detail,
        )

    changed: set[str] = set()
    any_diff_ok = False
    last_diff_err = ""
    for diff_range in (f"{base}...HEAD", "ORIG_HEAD..HEAD"):
        diff_rc, diff_out, diff_err = runner(["git", "diff", "--name-only", diff_range], worktree_dir)
        if diff_rc == 0:
            any_diff_ok = True
            for line in diff_out.splitlines():
                if cleaned := normalize_repo_path(line):
                    changed.add(cleaned)
        else:
            last_diff_err = _error_detail(diff_out, diff_err, f"git diff --name-only {diff_range} failed")

    if not any_diff_ok:
        return SyncResult(ok=False, detail=last_diff_err)

    changed_files = tuple(sorted(changed))
    regen_cmd_raw = os.environ.get("FACTORY_REGEN_CMD", "").strip()
    if regen_cmd_raw and any(path.startswith(CONTRACT_TRIGGER_PREFIXES) for path in changed_files):
        regen_rc, regen_out, regen_err = runner(shlex.split(regen_cmd_raw), worktree_dir)
        if regen_rc != 0:
            return SyncResult(
                ok=False,
                changed_files=changed_files,
                detail=_error_detail(regen_out, regen_err, "contracts regen failed"),
            )
        return SyncResult(ok=True, contracts_regenerated=True, changed_files=changed_files)

    return SyncResult(ok=True, contracts_regenerated=False, changed_files=changed_files)
