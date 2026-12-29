"""Shared environment-driven defaults for orca-factory."""

from __future__ import annotations

import os
from pathlib import Path


def env_str(name: str, default: str = "") -> str:
    value = os.environ.get(name)
    return value.strip() if value is not None and value.strip() else default


def env_path(name: str, default: Path) -> Path:
    raw = os.environ.get(name)
    return Path(raw).expanduser() if raw and raw.strip() else default


def env_tuple(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def default_cache_root() -> Path:
    return env_path("FACTORY_CACHE_ROOT", Path.home() / ".cache" / "factory")


def default_worktree_root() -> Path:
    return env_path("FACTORY_WORKTREE_ROOT", default_cache_root() / "worktrees")


def default_trail_root() -> Path:
    return env_path("FACTORY_TRAIL_ROOT", default_cache_root() / "trails")


def default_python_venv() -> Path:
    return env_path("FACTORY_PYTHON_VENV", Path(".venv"))


def default_orca_root() -> Path:
    return env_path("FACTORY_ORCA_ROOT", Path.home() / "orca" / "workspaces")


def default_orca_repo() -> str:
    return env_str("FACTORY_ORCA_REPO", "")


def default_shared_prefixes() -> tuple[str, ...]:
    return env_tuple("FACTORY_SHARED_PREFIXES", ("src/models/", "src/api/"))


def default_deferred_path() -> Path:
    return env_path("FACTORY_DEFERRED_PATH", Path("docs/deferred-features.md"))


def default_distress_spool() -> Path:
    if explicit := os.environ.get("FACTORY_DISTRESS_SPOOL"):
        return Path(explicit).expanduser()
    if runner_temp := os.environ.get("RUNNER_TEMP"):
        return Path(runner_temp) / "distress"
    return Path.home() / ".local" / "state" / "orca-factory" / "distress"


def default_check_lane_hosts() -> str:
    return env_str("FACTORY_CHECK_LANE_HOSTS", "")


def default_check_extra_instructions() -> str:
    return os.environ.get("FACTORY_CHECK_EXTRA_INSTRUCTIONS", "").strip()


def default_exec_extra_rules() -> str:
    return os.environ.get("FACTORY_EXEC_EXTRA_RULES", "").strip()
