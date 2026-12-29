from __future__ import annotations

import subprocess
from pathlib import Path

from test_factory_pr_body import CODE, GOOD

from orca_factory import _verification_record as verification_record
from orca_factory import implement, pr_body

CHECK = {"command": "python -m pytest tools/tests/test_factory_pr_body.py -q", "outcome": "passed", "evidence": "artifacts/pytest.log"}


def _repo(tmp_path: Path) -> tuple[Path, str]:
    path = tmp_path / "clone"
    path.mkdir()
    run = lambda *args: subprocess.run(
        ["git", "-C", str(path), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.strip()
    run("init", "-q")
    (path / "f.txt").write_text("x")
    run("add", "f.txt")
    run("commit", "-qm", "base")
    return path, run("rev-parse", "HEAD")


def _factory_body(repo_dir: Path, sha: str) -> str:
    record = verification_record.render({"checks": [CHECK], "tests": [], "not_checked": []}, "none", "lane-a")
    human = pr_body.compose(GOOD, CODE)
    convergence = "## Plan convergence\n\n" + implement.convergence_table([{"item": "build it", "status": "met", "evidence": "f.txt"}])
    return verification_record.upsert(f"Closes #9\n\n{human.rstrip()}\n\n{convergence}", record, sha)


def test_factory_body_passes_the_pr_body_lint_and_the_verification_record_lint(tmp_path: Path) -> None:
    repo_dir, sha = _repo(tmp_path)
    body = _factory_body(repo_dir, sha)
    assert pr_body.require_compliant(body, CODE) is None
    verdict, _ = verification_record.lint(body, sha, repo_dir, {verification_record.AUTOMATION_LABEL})
    assert verdict == "current"


def test_factory_body_fails_the_record_lint_when_briefing_exceeds_the_budget(tmp_path: Path) -> None:
    repo_dir, sha = _repo(tmp_path)
    long_refs = {**GOOD, "What changed": "\n".join(f"- change {i}" for i in range(45))}
    record = verification_record.render({"checks": [CHECK], "tests": [], "not_checked": []}, "none", "lane-a")
    body = verification_record.upsert(f"Closes #9\n\n{pr_body.compose(long_refs, CODE).rstrip()}", record, sha)
    verdict, _ = verification_record.lint(body, sha, repo_dir, {verification_record.AUTOMATION_LABEL})
    assert verdict == "malformed:briefing"
