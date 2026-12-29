from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from pathlib import Path

from orca_factory import _pr_body_rules as pr_body_lint

Git = Callable[[list[str], Path], str]


def changed_paths(git: Git, worktree: Path, base: str, head: str = "HEAD") -> list[str]:
    return [line.strip() for line in git(["diff", "--name-only", f"{base}...{head}"], worktree).splitlines() if line.strip()]


def compose(sections: Mapping[str, str], paths: Iterable[str]) -> str:
    names = list(paths)
    return pr_body_lint.render_body({name: sections.get(name, "") for name in pr_body_lint.required_sections(names)}, names)


def require_compliant(body: str, paths: Iterable[str]) -> None:
    if problems := pr_body_lint.lint(body, list(paths)):
        raise ValueError("PR body is not compliant: " + "; ".join(problems))
