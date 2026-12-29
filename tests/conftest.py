from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _tests_never_reach_the_real_orca(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Prevent any test from invoking a real Orca CLI binary."""
    from orca_factory import orca_pane

    monkeypatch.setattr(orca_pane, "ORCA_CLI", "orca-cli-forbidden-in-tests--inject-an-orca-fake")
    yield
    orca_pane._OPEN_SESSIONS.clear()


@pytest.fixture(autouse=True)
def _factory_state_stays_in_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all factory runtime state inside tmp_path during tests."""
    from orca_factory import implement, spec

    monkeypatch.setenv("FACTORY_DISPATCH_FILE", str(tmp_path / "factory" / "dispatches.json"))
    monkeypatch.setenv("FACTORY_NOTIFY_LOG", str(tmp_path / "factory" / "notifications.jsonl"))
    monkeypatch.setenv("FACTORY_TELEMETRY_PATH", str(tmp_path / "factory" / "telemetry.jsonl"))
    monkeypatch.setenv("FACTORY_MODEL_COOLDOWNS_PATH", str(tmp_path / "factory" / "model_cooldowns.json"))
    monkeypatch.setattr(implement, "WORKTREE_ROOT", tmp_path / "factory" / "worktrees")
    monkeypatch.setattr(implement, "TRAIL_ROOT", tmp_path / "factory" / "trails")
    monkeypatch.setattr(spec, "WORKTREE_ROOT", tmp_path / "factory" / "worktrees")
    fake_run_pi = tmp_path / "run_pi.py"
    fake_run_pi.write_text("# test stub\n", encoding="utf-8")
    monkeypatch.setenv("FACTORY_RUN_PI", str(fake_run_pi))


@pytest.fixture
def no_live_reaper(monkeypatch: pytest.MonkeyPatch) -> list[dict]:
    """Disable startup orphan reaping in tests that invoke tick.main with a temp lock."""
    from orca_factory import orca_pane

    calls: list[dict] = []
    monkeypatch.setattr(orca_pane, "reap_orphan_sessions", lambda **kwargs: calls.append(kwargs) or [])
    return calls


@pytest.fixture(scope="session")
def require_symlinks(tmp_path_factory: pytest.TempPathFactory) -> None:
    base = tmp_path_factory.mktemp("symlink-probe")
    target = base / "target.txt"
    target.write_text("probe", encoding="utf-8")
    try:
        os.symlink(target, base / "link.txt")
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"symlink creation not permitted on this host ({type(exc).__name__}: {exc})")


@pytest.fixture(autouse=True)
def factory_push_gate_calls(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> list[tuple[Path, str]]:
    """Stub push gate in unit tests driving fake git on non-existent worktrees."""
    calls: list[tuple[Path, str]] = []
    if request.module.__name__.startswith("test_factory"):
        from orca_factory import implement

        monkeypatch.setattr(implement, "run_push_gate", lambda worktree, base: calls.append((worktree, base)))
    return calls
