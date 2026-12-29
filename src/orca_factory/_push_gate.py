"""Configurable pre-push verification gate used before pushing factory branches."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

GIT_TIMEOUT = 120
GATE_TIMEOUT = 300


def _changed_python(repo: Path, base: str) -> list[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), "diff", "--name-only", "--diff-filter=d", "-z", f"{base}...HEAD"],
        capture_output=True,
        text=True,
        check=False,
        timeout=GIT_TIMEOUT,
    )
    if proc.returncode != 0:
        return []
    return sorted(name for name in proc.stdout.split("\0") if name.endswith(".py"))


def run_gate(repo: Path, *, base: str | None = None) -> tuple[int, list[str]]:
    """Run FACTORY_PUSH_GATE_CMD if configured, else ruff check on changed Python files."""
    if cmd_raw := os.environ.get("FACTORY_PUSH_GATE_CMD", "").strip():
        argv = shlex.split(cmd_raw)
        if base:
            argv = [arg.replace("{base}", base) for arg in argv]
        proc = subprocess.run(argv, cwd=repo, capture_output=True, text=True, check=False, timeout=GATE_TIMEOUT)
        if proc.returncode != 0:
            detail = (proc.stdout + proc.stderr).strip()
            return 1, [f"configured push gate failed:\n{detail}"]
        return 0, [f"configured push gate passed ({cmd_raw})"]

    files = _changed_python(repo, base) if base else []
    if not files:
        return 0, ["no changed Python files to lint"]

    ruff = shutil.which("ruff")
    if not ruff:
        return 0, [f"ruff not installed; skipped lint for {len(files)} changed Python file(s)"]

    proc = subprocess.run(
        [ruff, "check", "--no-cache", "--output-format", "concise", *files],
        cwd=repo,
        capture_output=True,
        text=True,
        check=False,
        timeout=GATE_TIMEOUT,
    )
    if proc.returncode != 0:
        detail = (proc.stdout + proc.stderr).strip()
        return 1, [f"ruff failed on changed Python files:\n{detail}"]
    return 0, [f"{len(files)} Python file(s) clean"]
