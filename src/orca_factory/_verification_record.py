"""Self-contained machine-generated PR verification record renderer and linter."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from orca_factory._scrub import scrub_text

START = "<!-- verification-record:start -->"
END = "<!-- verification-record:end -->"
RESULTS = ("PASS", "ISSUES", "BLOCKED")
OUTCOMES = ("passed", "failed", "skipped")
AUTOMATION_LABEL = "automation"
AUTOMATED_REPAIR_SUBJECT = "fix(pr): apply automated review repairs"
BOT_AUTHOR_SUFFIX = "[bot]"
MAX_BRIEFING_LINES = 40
PARTS = ("Checks", "Tests changed", "Not checked")
CHECK_LINE = re.compile(r"^- `(?P<cmd>[^`]+)`(?P<rest>.*)$")
OUTCOME = re.compile(r"^ — (?P<outcome>passed|failed|skipped)(?::\s*(?P<reason>[^—]*?))?\s*(?: — (?P<evidence>.*?))?\s*$")
SHA_LINE = re.compile(r"^Verified commit: ([0-9a-f]{40})$", re.M)
RESULT_LINE = re.compile(r"^Result: (.*)$", re.M)
VERIFIED_LINE = re.compile(r"^Verified commit: .*$", re.M)
CONVERGENCE_SECTION = re.compile(r"^## Plan convergence[^\n]*\n.*?(?=^## |\Z)", re.M | re.S)


def _inline_text(value: object) -> str:
    return " ".join(str(value).split()).replace("#", "").replace("`", "'")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _checks(data: dict[str, Any]) -> list[dict[str, Any]]:
    checks = data.get("checks", [])
    if not isinstance(checks, list):
        raise ValueError("checks must be a list")
    for c in checks:
        if not isinstance(c, dict) or not _text(c.get("command")):
            raise ValueError("every check needs a command")
        if c.get("outcome") not in OUTCOMES:
            raise ValueError(f"check '{c['command']}' outcome must be passed, failed or skipped")
        if not _text(c.get("evidence")):
            raise ValueError(f"check '{c['command']}' has no evidence pointer")
        if c["outcome"] != "passed" and not _text(c.get("reason")):
            raise ValueError(f"check '{c['command']}' has no reason")
    return checks


def _items(data: dict[str, Any], key: str) -> list[str]:
    items = data.get(key, [])
    if not isinstance(items, list) or not all(isinstance(i, str) and i.strip() for i in items):
        raise ValueError(f"{key} must be a list of non-empty strings")
    return items


def _check_line(c: dict[str, Any]) -> str:
    if c["outcome"] == "passed":
        return f"- `{c['command']}` — passed — {c['evidence']}"
    return f"- `{c['command']}` — {c['outcome']}: {c['reason']} — {c['evidence']}"


def _failing_section(data: dict[str, Any]) -> list[str]:
    failing = data.get("failing_tests", [])
    if not isinstance(failing, list) or not all(isinstance(i, str) for i in failing):
        raise ValueError("failing_tests must be a list of strings")
    return ["### Failing tests", *(f"- {_inline_text(i)}" for i in failing), ""] if failing else []


def render(data: dict[str, Any], trail: str, writer: str) -> str:
    if not isinstance(data, dict):
        raise ValueError("checks JSON must be an object")
    checks, tests, not_checked = _checks(data), _items(data, "tests"), _items(data, "not_checked")
    result = (
        "BLOCKED"
        if not checks
        else ("ISSUES" if not_checked or any(c["outcome"] != "passed" for c in checks) else "PASS")
    )
    lines = [
        "## Verification",
        "Verified commit: pending",
        f"Result: {result}",
        f"Writer: {writer}",
        f"Trail: {trail}",
        "",
        "### Checks",
        *([_check_line(c) for c in checks] or ["- none"]),
        "",
        *_failing_section(data),
        "### Tests changed",
        *([f"- {t}" for t in tests] or ["- none"]),
        "",
        "### Not checked",
        *([f"- {i}" for i in not_checked] or ["- nothing"]),
    ]
    return scrub_text("\n".join(lines) + "\n", [])


def _subsections(record: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in record.splitlines():
        if line.startswith("### "):
            current = line[4:].strip()
            sections[current] = []
        elif line.startswith("## "):
            current = None
        elif current is not None and line.startswith("- "):
            sections[current].append(line)
    return sections


def _check_problem(line: str) -> str | None:
    if (match := CHECK_LINE.match(line)) is None:
        return f"Check '{line[2:]}' has no command."
    cmd = match.group("cmd")
    if (outcome := OUTCOME.match(match.group("rest"))) is None:
        return f"Check '{cmd}' has no outcome."
    if outcome.group("outcome") != "passed" and not outcome.group("reason"):
        return f"Check '{cmd}' has no reason."
    return f"Check '{cmd}' has no evidence pointer." if not outcome.group("evidence") else None


def _problems(record: str) -> list[tuple[str, str]]:
    if not re.search(r"^## Verification$", record, re.M):
        return [("Verification", "Verification record is missing Verification.")]
    found: list[tuple[str, str]] = []
    if not SHA_LINE.search(record):
        found.append(("Verified commit", "Verification record is missing Verified commit."))
    if (res := RESULT_LINE.search(record)) is None:
        found.append(("Result", "Verification record is missing Result."))
    elif res.group(1) not in RESULTS:
        found.append(("Result", "Result must be PASS, ISSUES or BLOCKED."))
    for field in ("Writer", "Trail"):
        if not re.search(rf"^{field}: \S", record, re.M):
            found.append((field, f"Verification record is missing {field}."))
    sections = _subsections(record)
    for part in PARTS:
        if not sections.get(part):
            found.append((part, f"Verification record is missing {part}."))
    for line in sections.get("Checks", []):
        if line != "- none" and (problem := _check_problem(line)):
            found.append(("check", problem))
    return found


def briefing_line_count(body: str) -> int:
    human = CONVERGENCE_SECTION.sub("", re.sub(re.escape(START) + r".*?" + re.escape(END), "", body, flags=re.S))
    return sum(1 for line in human.splitlines() if line.strip())


def _git(repo_dir: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo_dir, capture_output=True, text=True, timeout=60, check=False)


def _commit_exists(repo_dir: Path, ref: str) -> bool:
    return _git(repo_dir, "rev-parse", "--verify", f"{ref}^{{commit}}").returncode == 0


def lint(body: str, head: str, repo_dir: Path, labels: set[str], base_ref: str | None = None) -> tuple[str, str]:
    if AUTOMATION_LABEL not in labels:
        return "not-applicable", "PR has no automation label."
    if (match := re.search(re.escape(START) + r"(.*?)" + re.escape(END), body, re.S)) is None:
        return "missing", "No verification record in the PR description."
    if briefing_line_count(body) > MAX_BRIEFING_LINES:
        return "malformed:briefing", f"PR description is over {MAX_BRIEFING_LINES} lines."
    if problems := _problems(record := match.group(1)):
        return f"malformed:{problems[0][0]}", problems[0][1]
    sha_match = SHA_LINE.search(record)
    assert sha_match is not None
    sha = sha_match.group(1)
    if not _commit_exists(repo_dir, head):
        return "missing-history:head", f"PR head commit {head[:7]} is not in the clone."
    if base_ref is not None and not _commit_exists(repo_dir, base_ref):
        return "missing-history:base", f"Base ref {base_ref} is not in the clone."
    if not _commit_exists(repo_dir, sha):
        shallow = _git(repo_dir, "rev-parse", "--is-shallow-repository")
        if shallow.returncode == 0 and shallow.stdout.strip() == "true":
            return "missing-history:shallow", f"Verified commit {sha[:7]} is not reachable in this shallow clone."
        return "missing-history:verified-commit", f"Verified commit {sha[:7]} is not in the clone."
    ancestry = _git(repo_dir, "merge-base", "--is-ancestor", sha, head)
    if ancestry.returncode == 1:
        rev = _git(repo_dir, "merge-base", "--is-ancestor", head, sha)
        if rev.returncode == 0:
            return "divergent:ahead", f"Verified commit {sha[:7]} is ahead of PR head {head[:7]}."
        if rev.returncode == 1:
            return "divergent:history", f"Verified commit {sha[:7]} is not an ancestor of PR head {head[:7]}."
        return "missing-history:ancestry", f"Unable to determine ancestry between {sha[:7]} and {head[:7]}."
    if ancestry.returncode != 0:
        return "missing-history:ancestry", f"Unable to determine ancestry between {sha[:7]} and {head[:7]}."
    stale = _git(repo_dir, "rev-list", "--no-merges", f"{sha}..{head}", *([f"^{base_ref}"] if base_ref else []))
    if stale.returncode != 0:
        return "missing-history:ancestry", f"Unable to determine ancestry between {sha[:7]} and {head[:7]}."
    if not (later := stale.stdout.split()):
        return "current", f"Verification record covers {sha[:7]}; no later non-merge commits."
    subjects = _git(repo_dir, "show", "--no-patch", "--format=%an%x00%s", *later)
    if subjects.returncode != 0:
        return "missing-history:ancestry", f"Unable to determine ancestry between {sha[:7]} and {head[:7]}."
    human = [
        s
        for a, _, s in (line.partition("\0") for line in subjects.stdout.splitlines())
        if not (s.startswith(AUTOMATED_REPAIR_SUBJECT) or a.endswith(BOT_AUTHOR_SUFFIX))
    ]
    if human:
        return (
            f"stale:{len(human)}",
            f"Verification record covers {sha[:7]}; {len(human)} later non-merge commit(s) are not automated repairs.",
        )
    return "current", f"Verification record covers {sha[:7]}; later commits are automated repairs only."


def upsert(body: str, record: str, sha: str) -> str:
    record = VERIFIED_LINE.sub(lambda _: f"Verified commit: {sha}", record, count=1)
    if problems := _problems(record):
        raise ValueError(problems[0][1])
    block = f"{START}\n{record.rstrip()}\n{END}"
    if existing := re.search(re.escape(START) + r".*?" + re.escape(END), body, re.S):
        return body[: existing.start()] + block + body[existing.end() :]
    return f"{body.rstrip()}\n\n{block}\n"
