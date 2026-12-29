"""Tests for lease-based worktree and overlay mount reaping."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from orca_factory.worktree_reaper import (
    LEASE_FILENAME,
    ReapReport,
    WorktreeLease,
    is_pid_alive,
    read_lease,
    reap_stale_worktrees,
    write_lease,
)


def _ok(cmd, stdout: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(cmd), 0, stdout=stdout, stderr="")


def _fail(cmd, stderr: str = "boom", returncode: int = 1) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(list(cmd), returncode, stdout="", stderr=stderr)


def _set_mtime(path: Path, timestamp: float) -> None:
    os.utime(path, (timestamp, timestamp))


def test_write_and_read_lease_roundtrip(tmp_path: Path):
    wt = tmp_path / "wt-1"
    lease_path = write_lease(wt, issue=42, branch="factory/issue-42", pid=12345, started_at=1700000000.5)
    assert lease_path == wt / LEASE_FILENAME
    assert lease_path.is_file()
    assert read_lease(wt) == WorktreeLease(pid=12345, started_at=1700000000.5, issue=42, branch="factory/issue-42")
    assert list(wt.glob("*.tmp")) == []


def test_write_lease_defaults_to_current_pid(tmp_path: Path):
    wt = tmp_path / "wt-default"
    write_lease(wt, issue=7, branch="factory/issue-7")
    lease = read_lease(wt)
    assert lease is not None
    assert lease.pid == os.getpid()
    assert lease.issue == 7
    assert lease.branch == "factory/issue-7"
    assert lease.started_at > 0


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        '{"pid": "123", "started_at": 1.0, "issue": 1, "branch": "b"}',
        '{"pid": true, "started_at": 1.0, "issue": 1, "branch": "b"}',
        '{"pid": 123, "started_at": true, "issue": 1, "branch": "b"}',
        '{"pid": 123, "started_at": 1.0, "issue": false, "branch": "b"}',
        '{"pid": 123, "started_at": 1.0, "issue": 1}',
    ],
)
def test_read_lease_returns_none_for_invalid_json(tmp_path: Path, content: str):
    wt = tmp_path / "corrupt"
    wt.mkdir()
    (wt / LEASE_FILENAME).write_text(content, encoding="utf-8")
    assert read_lease(wt) is None
    assert read_lease(tmp_path / "missing") is None


def test_is_pid_alive_handles_signal_outcomes(monkeypatch: pytest.MonkeyPatch):
    assert is_pid_alive(0) is False
    assert is_pid_alive(-5) is False

    def raise_lookup(_pid: int, _sig: int) -> None:
        raise ProcessLookupError

    monkeypatch.setattr(os, "kill", raise_lookup)
    assert is_pid_alive(999999) is False

    def raise_permission(_pid: int, _sig: int) -> None:
        raise PermissionError

    monkeypatch.setattr(os, "kill", raise_permission)
    assert is_pid_alive(1) is True

    monkeypatch.setattr(os, "kill", lambda _pid, _sig: None)
    assert is_pid_alive(123) is True


def test_missing_worktrees_root_returns_empty_report(tmp_path: Path):
    commands: list[list[str]] = []
    report = reap_stale_worktrees(
        tmp_path / "does-not-exist",
        tmp_path / "repo",
        run=lambda cmd: (commands.append(list(cmd)), _ok(cmd))[1],
        read_mounts=lambda: [],
    )
    assert report == ReapReport(unmounted=(), removed=(), skipped_live=(), errors=())
    assert commands == []


def test_live_lease_is_preserved(tmp_path: Path):
    root = tmp_path / "worktrees"
    wt = root / "live"
    wt.mkdir(parents=True)
    write_lease(wt, issue=10, branch="b10", pid=111, started_at=100.0)
    commands: list[list[str]] = []

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        run=lambda cmd: (commands.append(list(cmd)), _ok(cmd))[1],
        read_mounts=lambda: [],
        pid_alive=lambda pid: pid == 111,
        now=10_000_000.0,
    )

    assert wt.exists()
    assert report.skipped_live == (str(wt.resolve()),)
    assert report.removed == ()
    assert report.unmounted == ()
    assert report.errors == ()
    assert commands[-1] == ["git", "-C", str(tmp_path / "repo"), "worktree", "prune"]


def test_dead_lease_is_reaped_and_git_worktree_unlocked_and_removed(tmp_path: Path):
    root = tmp_path / "worktrees"
    repo = tmp_path / "repo"
    entry = root / "dead"
    wt = entry / "wt"
    wt.mkdir(parents=True)
    write_lease(entry, issue=11, branch="b11", pid=222, started_at=100.0)
    commands: list[list[str]] = []

    def fake_run(cmd):
        cmd_list = list(cmd)
        commands.append(cmd_list)
        if cmd_list[-2:] == ["list", "--porcelain"]:
            return _ok(cmd_list, stdout=f"worktree {wt.resolve()}\nHEAD abc\n")
        if "unlock" in cmd_list:
            return _fail(cmd_list, stderr="not locked")
        return _ok(cmd_list)

    report = reap_stale_worktrees(
        root,
        repo,
        run=fake_run,
        read_mounts=lambda: [],
        pid_alive=lambda _pid: False,
        now=200.0,
    )

    assert not entry.exists()
    assert report.removed == (str(entry.resolve()),)
    assert report.skipped_live == ()
    assert report.errors == ()
    assert commands == [
        ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
        ["git", "-C", str(repo), "worktree", "unlock", str(wt.resolve())],
        ["git", "-C", str(repo), "worktree", "remove", "--force", str(wt.resolve())],
        ["git", "-C", str(repo), "worktree", "prune"],
    ]


def test_fresh_unleased_skipped_and_stale_unleased_reaped(tmp_path: Path):
    root = tmp_path / "worktrees"
    fresh = root / "fresh"
    stale = root / "stale"
    fresh.mkdir(parents=True)
    stale.mkdir(parents=True)
    now = 100_000.0
    _set_mtime(fresh, now - 100)
    _set_mtime(stale, now - 90_000)

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        max_age_seconds=86400,
        run=lambda cmd: _ok(cmd),
        read_mounts=lambda: [],
        now=now,
    )

    assert fresh.exists()
    assert not stale.exists()
    assert report.skipped_live == (str(fresh.resolve()),)
    assert report.removed == (str(stale.resolve()),)
    assert report.errors == ()


def test_corrupt_lease_is_treated_as_unleased(tmp_path: Path):
    root = tmp_path / "worktrees"
    fresh_corrupt = root / "fresh-corrupt"
    stale_corrupt = root / "stale-corrupt"
    fresh_corrupt.mkdir(parents=True)
    stale_corrupt.mkdir(parents=True)
    (fresh_corrupt / LEASE_FILENAME).write_text("{bad", encoding="utf-8")
    (stale_corrupt / LEASE_FILENAME).write_text("{bad", encoding="utf-8")
    now = 200_000.0
    _set_mtime(fresh_corrupt, now - 60)
    _set_mtime(stale_corrupt, now - 100_000)

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        max_age_seconds=86400,
        run=lambda cmd: _ok(cmd),
        read_mounts=lambda: [],
        now=now,
    )

    assert fresh_corrupt.exists()
    assert not stale_corrupt.exists()
    assert report.skipped_live == (str(fresh_corrupt.resolve()),)
    assert report.removed == (str(stale_corrupt.resolve()),)
    assert report.errors == ()


def test_overlay_mount_unmounted_before_removal(tmp_path: Path):
    root = tmp_path / "worktrees"
    entry = root / "wt-1"
    sibling = root / "wt-10"
    overlay = entry / "overlay"
    overlay.mkdir(parents=True)
    sibling.mkdir(parents=True)
    now = 200_000.0
    _set_mtime(entry, now - 100_000)
    _set_mtime(sibling, now - 100)
    events: list[tuple[str, bool]] = []

    def fake_run(cmd):
        cmd_list = list(cmd)
        if cmd_list[0] == "fusermount3":
            events.append((f"unmount:{cmd_list[-1]}", entry.exists()))
        elif cmd_list[-1] == "prune":
            events.append(("prune", entry.exists()))
        return _ok(cmd_list)

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        max_age_seconds=86400,
        run=fake_run,
        read_mounts=lambda: [str(entry.resolve()), str(overlay.resolve()), str(sibling.resolve() / "overlay")],
        now=now,
    )

    assert not entry.exists()
    assert sibling.exists()
    assert report.unmounted == (str(overlay.resolve()), str(entry.resolve()))
    assert report.removed == (str(entry.resolve()),)
    assert report.skipped_live == (str(sibling.resolve()),)
    assert report.errors == ()
    assert events == [
        (f"unmount:{overlay.resolve()}", True),
        (f"unmount:{entry.resolve()}", True),
        ("prune", False),
    ]


def test_mount_failure_prevents_unsafe_rmtree(tmp_path: Path):
    root = tmp_path / "worktrees"
    entry = root / "mounted"
    overlay = entry / "overlay"
    overlay.mkdir(parents=True)
    write_lease(entry, issue=12, branch="b12", pid=333, started_at=10.0)
    commands: list[list[str]] = []

    def fake_run(cmd):
        cmd_list = list(cmd)
        commands.append(cmd_list)
        if cmd_list[0] == "fusermount3":
            return _fail(cmd_list, stderr="device busy")
        return _ok(cmd_list)

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        run=fake_run,
        read_mounts=lambda: [str(overlay.resolve())],
        pid_alive=lambda _pid: False,
        now=100.0,
    )

    assert entry.exists()
    assert overlay.exists()
    assert report.removed == ()
    assert report.unmounted == ()
    assert len(report.errors) == 1
    assert "device busy" in report.errors[0]
    assert not any("remove" in cmd for cmd in commands)


def test_dry_run_makes_zero_mutations(tmp_path: Path):
    root = tmp_path / "worktrees"
    repo = tmp_path / "repo"
    entry = root / "stale"
    overlay = entry / "overlay"
    overlay.mkdir(parents=True)
    write_lease(entry, issue=13, branch="b13", pid=444, started_at=10.0)
    commands: list[list[str]] = []

    report = reap_stale_worktrees(
        root,
        repo,
        dry_run=True,
        run=lambda cmd: (commands.append(list(cmd)), _ok(cmd))[1],
        read_mounts=lambda: [str(overlay.resolve())],
        pid_alive=lambda _pid: False,
        now=100.0,
    )

    assert entry.exists()
    assert overlay.exists()
    assert report.unmounted == (str(overlay.resolve()),)
    assert report.removed == (str(entry.resolve()),)
    assert report.errors == ()
    assert commands == [["git", "-C", str(repo), "worktree", "list", "--porcelain"]]


def test_path_containment_refuses_escape_symlink_and_outside_mount(tmp_path: Path):
    root = tmp_path / "worktrees"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    sentinel = outside / "keep.txt"
    sentinel.write_text("safe", encoding="utf-8")
    escape = root / "escape"
    escape.symlink_to(outside, target_is_directory=True)
    commands: list[list[str]] = []

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        run=lambda cmd: (commands.append(list(cmd)), _ok(cmd))[1],
        read_mounts=lambda: [str(outside.resolve())],
        now=100_000.0,
    )

    assert outside.exists()
    assert sentinel.read_text(encoding="utf-8") == "safe"
    assert report.removed == ()
    assert report.unmounted == ()
    assert len(report.errors) == 1
    assert "outside root" in report.errors[0]
    assert not any(cmd[0] == "fusermount3" for cmd in commands)


@pytest.mark.parametrize(
    "started_at",
    ["NaN", "Infinity", "-Infinity", "9" * 400],
)
def test_read_lease_rejects_non_finite_or_overflowing_started_at(tmp_path: Path, started_at: str):
    wt = tmp_path / "bad-start"
    wt.mkdir()
    (wt / LEASE_FILENAME).write_text(
        '{"pid": 1, "started_at": ' + started_at + ', "issue": 1, "branch": "b"}', encoding="utf-8"
    )
    assert read_lease(wt) is None


def test_read_lease_rejects_oversized_pid_and_non_string_branch(tmp_path: Path):
    wt = tmp_path / "bad-pid"
    wt.mkdir()
    lease = wt / LEASE_FILENAME
    lease.write_text('{"pid": ' + "9" * 30 + ', "started_at": 1.0, "issue": 1, "branch": "b"}', encoding="utf-8")
    assert read_lease(wt) is None
    lease.write_text('{"pid": 1, "started_at": 1.0, "issue": 1, "branch": 5}', encoding="utf-8")
    assert read_lease(wt) is None


def test_is_pid_alive_treats_overflow_as_dead(monkeypatch: pytest.MonkeyPatch):
    def raise_overflow(_pid: int, _sig: int) -> None:
        raise OverflowError

    monkeypatch.setattr(os, "kill", raise_overflow)
    assert is_pid_alive(2**40) is False


def test_stale_unleased_worktree_with_uncommitted_changes_is_kept(tmp_path: Path):
    root = tmp_path / "worktrees"
    entry = root / "dirty"
    (entry / "wt").mkdir(parents=True)
    now = 200_000.0
    _set_mtime(entry, now - 100_000)
    commands: list[list[str]] = []

    def fake_run(cmd):
        commands.append(list(cmd))
        if "status" in cmd:
            return _ok(cmd, stdout=" M tools/factory/a.py\n")
        return _ok(cmd)

    report = reap_stale_worktrees(root, tmp_path / "repo", run=fake_run, read_mounts=lambda: [], now=now)

    assert entry.exists()
    assert report.removed == ()
    assert report.skipped_live == (str(entry.resolve()),)
    assert not any("remove" in cmd for cmd in commands)


def test_stale_unleased_worktree_with_clean_status_is_reaped(tmp_path: Path):
    root = tmp_path / "worktrees"
    entry = root / "clean"
    (entry / "wt").mkdir(parents=True)
    now = 200_000.0
    _set_mtime(entry, now - 100_000)

    report = reap_stale_worktrees(root, tmp_path / "repo", run=lambda cmd: _ok(cmd), read_mounts=lambda: [], now=now)

    assert not entry.exists()
    assert report.removed == (str(entry.resolve()),)


def test_proc_mounts_octal_escapes_are_decoded(monkeypatch: pytest.MonkeyPatch):
    from orca_factory import worktree_reaper

    assert worktree_reaper._unescape_mount_path("/a/my\\040wt/over\\011lay") == "/a/my wt/over\tlay"
    monkeypatch.setattr(
        worktree_reaper.Path,
        "read_text",
        lambda self, *args, **kwargs: "fuse-overlayfs /a/my\\040wt/overlay fuse.fuse-overlayfs rw 0 0\nbad\n",
    )
    assert worktree_reaper._default_read_mounts() == ["/a/my wt/overlay"]


def test_mount_paths_with_spaces_are_unmounted_with_decoded_path(tmp_path: Path):
    root = tmp_path / "worktrees"
    entry = root / "my wt"
    overlay = entry / "over lay"
    overlay.mkdir(parents=True)
    now = 200_000.0
    _set_mtime(entry, now - 100_000)
    commands: list[list[str]] = []
    escaped = str(overlay.resolve())

    report = reap_stale_worktrees(
        root,
        tmp_path / "repo",
        run=lambda cmd: (commands.append(list(cmd)), _ok(cmd))[1],
        read_mounts=lambda: [escaped],
        now=now,
    )

    assert [c for c in commands if c[0] == "fusermount3"] == [["fusermount3", "-uz", str(overlay.resolve())]]
    assert report.unmounted == (str(overlay.resolve()),)
    assert report.errors == ()
