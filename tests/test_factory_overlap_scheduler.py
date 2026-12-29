"""Unit tests for overlap-aware dispatch and pre-push sync helper."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

from orca_factory import labels
from orca_factory.overlap_scheduler import (
    CONTRACT_TRIGGER_PREFIXES,
    SyncResult,
    planned_files_for,
    pre_push_sync,
    select_non_overlapping,
)


@dataclass(frozen=True)
class _Candidate:
    number: int


class _FakeGitHub:
    def __init__(self, comments_by_issue: dict[int, list[str]]) -> None:
        self._comments = comments_by_issue

    def issue_comments(self, number: int) -> list[str]:
        return list(self._comments.get(number, ()))


def _plan_comment(paths: list[str]) -> str:
    bullets = "\n".join(f"- `{p}` (modify): update" for p in paths)
    return f"{labels.PLAN_COMMENT_PREFIX} (kind: bug, size: s)\n\n## Summary\n\nSummary.\n\n## Files\n\n{bullets}\n\n## Risks\n\n- none"


def test_planned_files_for_uses_latest_plan_comment_and_normalizes():
    gh = _FakeGitHub(
        {
            42: [
                _plan_comment(["old/file.py"]),
                "Regular human discussion comment",
                _plan_comment(["./tools\\factory\\a.py", "docs/notes.md", "./tools/factory/a.py"]),
                "Follow-up note after plan",
            ]
        }
    )
    assert planned_files_for(gh, 42) == {"tools/factory/a.py", "docs/notes.md"}


def test_planned_files_for_returns_empty_when_no_plan_comment():
    gh = _FakeGitHub({7: ["No plan here", f"{labels.SPEC_COMMENT_PREFIX}\n\n## Files\n\n- `a.py`"]})
    assert planned_files_for(gh, 7) == set()
    assert planned_files_for(gh, 999) == set()


def test_select_non_overlapping_skips_in_flight_conflicts():
    candidates = [_Candidate(1), _Candidate(2), _Candidate(3)]
    selected = select_non_overlapping(
        candidates,
        in_flight_files={100: {"a.py", "b.py"}},
        candidate_files={
            1: {"b.py", "c.py"},
            2: {"d.py"},
            3: {"e.py"},
        },
        cap=3,
    )
    assert [c.number for c in selected] == [2, 3]


def test_select_non_overlapping_skips_intra_batch_conflicts_and_preserves_priority():
    candidates = [_Candidate(10), _Candidate(20), _Candidate(30), _Candidate(40)]
    selected = select_non_overlapping(
        candidates,
        in_flight_files={},
        candidate_files={
            10: {"shared.py", "x.py"},
            20: {"shared.py", "y.py"},
            30: {"y.py"},
            40: {"x.py"},
        },
        cap=4,
    )
    assert [c.number for c in selected] == [10, 30]


def test_select_non_overlapping_allows_empty_planned_files():
    candidates = [_Candidate(1), _Candidate(2), _Candidate(3)]
    selected = select_non_overlapping(
        candidates,
        in_flight_files={50: {"busy.py"}},
        candidate_files={
            1: set(),
            2: {"busy.py"},
            3: set(),
        },
        cap=3,
    )
    assert [c.number for c in selected] == [1, 3]


def test_select_non_overlapping_respects_cap_zero_and_positive_cap():
    candidates = [_Candidate(1), _Candidate(2), _Candidate(3)]
    candidate_files = {1: {"a.py"}, 2: {"b.py"}, 3: {"c.py"}}
    assert (
        select_non_overlapping(
            candidates,
            in_flight_files={},
            candidate_files=candidate_files,
            cap=0,
        )
        == []
    )
    assert (
        select_non_overlapping(
            candidates,
            in_flight_files={},
            candidate_files=candidate_files,
            cap=-2,
        )
        == []
    )
    selected = select_non_overlapping(
        candidates,
        in_flight_files={},
        candidate_files=candidate_files,
        cap=2,
    )
    assert [c.number for c in selected] == [1, 2]


def test_pre_push_sync_clean_merge_no_regen(tmp_path: Path):
    calls: list[tuple[list[str], Path]] = []

    def fake_run(cmd, cwd):
        calls.append((list(cmd), cwd))
        if cmd[:2] == ["git", "diff"]:
            if cmd[3] == "origin/main...HEAD":
                return (0, "tools/factory/tick.py\n", "")
            return (0, "README.md\n", "")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result == SyncResult(
        ok=True,
        conflicted=False,
        contracts_regenerated=False,
        changed_files=("README.md", "tools/factory/tick.py"),
        detail="",
    )
    assert [c[0] for c in calls] == [
        ["git", "fetch", "origin", "main"],
        ["git", "merge", "--no-edit", "origin/main"],
        ["git", "diff", "--name-only", "origin/main...HEAD"],
        ["git", "diff", "--name-only", "ORIG_HEAD..HEAD"],
    ]
    assert all(c[1] == tmp_path for c in calls)


def test_pre_push_sync_triggers_regen_on_contract_prefix(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FACTORY_REGEN_CMD", f"{sys.executable} scripts/regen.py")
    calls: list[list[str]] = []
    trigger_file = f"{CONTRACT_TRIGGER_PREFIXES[0]}engineering.py"
    api_file = f"{CONTRACT_TRIGGER_PREFIXES[1]}routes.py"

    def fake_run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "diff"]:
            if cmd[3] == "origin/main...HEAD":
                return (0, f"./{trigger_file}\n", "")
            return (0, f"{api_file}\n", "")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is True
    assert result.conflicted is False
    assert result.contracts_regenerated is True
    assert result.changed_files == (api_file, trigger_file)
    assert calls[-1] == [sys.executable, "scripts/regen.py"]


def test_pre_push_sync_skips_regen_when_unconfigured(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("FACTORY_REGEN_CMD", raising=False)
    calls: list[list[str]] = []
    trigger_file = f"{CONTRACT_TRIGGER_PREFIXES[0]}engineering.py"

    def fake_run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "diff"]:
            return (0, f"{trigger_file}\n", "")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is True
    assert result.contracts_regenerated is False
    assert result.changed_files == (trigger_file,)
    assert all(c[0] == "git" for c in calls)


def test_pre_push_sync_merge_conflict_aborts_cleanly(tmp_path: Path):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "merge"] and cmd[2] == "--no-edit":
            return (1, "CONFLICT (content): Merge conflict in foo.py\n", "")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is False
    assert result.conflicted is True
    assert result.contracts_regenerated is False
    assert "CONFLICT" in result.detail
    assert calls == [
        ["git", "fetch", "origin", "main"],
        ["git", "merge", "--no-edit", "origin/main"],
        ["git", "merge", "--abort"],
    ]


def test_pre_push_sync_fetch_failure_returns_error(tmp_path: Path):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "fetch"]:
            return (128, "", "fatal: could not read from remote repository")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is False
    assert result.conflicted is False
    assert "could not read" in result.detail
    assert calls == [["git", "fetch", "origin", "main"]]


def test_pre_push_sync_regen_failure_returns_error(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FACTORY_REGEN_CMD", f"{sys.executable} scripts/regen.py")
    trigger_file = f"{CONTRACT_TRIGGER_PREFIXES[0]}session.py"

    def fake_run(cmd, cwd):
        if cmd[:2] == ["git", "diff"]:
            return (0, f"{trigger_file}\n", "")
        if cmd[0] == sys.executable:
            return (2, "", "regen exploded")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is False
    assert result.conflicted is False
    assert result.contracts_regenerated is False
    assert result.changed_files == (trigger_file,)
    assert "regen exploded" in result.detail


def test_pre_push_sync_handles_base_without_slash(tmp_path: Path):
    calls: list[list[str]] = []

    def fake_run(cmd, cwd):
        calls.append(list(cmd))
        if cmd[:2] == ["git", "diff"]:
            return (0, "", "")
        return (0, "", "")

    result = pre_push_sync(tmp_path, base="main", run=fake_run)
    assert result.ok is True
    assert calls[0] == ["git", "fetch", "origin", "main"]
    assert calls[1] == ["git", "merge", "--no-edit", "main"]


def test_planned_files_for_ignores_status_ledger():
    gh = _FakeGitHub({5: [_plan_comment(["docs/deferred-features.md", "tools/factory/a.py"])]})
    assert planned_files_for(gh, 5) == {"tools/factory/a.py"}


def test_pre_push_sync_non_conflict_merge_failure_is_not_reported_as_conflict(tmp_path: Path):
    def fake_run(cmd, cwd):
        if cmd[:2] == ["git", "merge"] and cmd[2] == "--no-edit":
            return (128, "", "fatal: refusing to merge unrelated histories")
        if cmd[:3] == ["git", "merge", "--abort"]:
            return (128, "", "fatal: There is no merge to abort")
        return (0, "", "")

    result = pre_push_sync(tmp_path, run=fake_run)
    assert result.ok is False
    assert result.conflicted is False
    assert "unrelated histories" in result.detail
    assert "git merge --abort failed" in result.detail


def test_default_run_converts_timeout_and_oserror(tmp_path: Path, monkeypatch):
    import subprocess

    from orca_factory import overlap_scheduler

    def raise_timeout(*_args, **_kwargs):
        raise subprocess.TimeoutExpired(cmd="git", timeout=180)

    monkeypatch.setattr(overlap_scheduler.subprocess, "run", raise_timeout)
    rc, out, err = overlap_scheduler._default_run(["git", "fetch"], tmp_path)
    assert (rc, out) == (124, "")
    assert "timed out" in err

    def raise_oserror(*_args, **_kwargs):
        raise FileNotFoundError("git missing")

    monkeypatch.setattr(overlap_scheduler.subprocess, "run", raise_oserror)
    rc, _, err = overlap_scheduler._default_run(["git", "fetch"], tmp_path)
    assert rc == 124
    assert "git missing" in err
