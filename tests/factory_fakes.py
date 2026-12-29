"""In-memory GitHub double shared by the software-factory tests."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from orca_factory.github import FACTORY_BRANCH_PREFIX, Issue, PullRequest


@dataclass
class FakeGitHub:
    issues: dict[int, dict] = field(default_factory=dict)
    comments: list[tuple[int, str]] = field(default_factory=list)
    prs: dict[str, PullRequest] = field(default_factory=dict)
    running_repairs: set[str] = field(default_factory=set)
    opened: list[tuple[str, str, str]] = field(default_factory=list)
    pr_texts: dict[int, tuple[str, str]] = field(default_factory=dict)
    pr_labels: dict[int, set[str]] = field(default_factory=dict)
    _next: int = 100

    def seed(
        self, number: int, title: str, labels: list[str], created: str | None = None, body: str = "", closed: bool = False
    ) -> None:
        self.issues[number] = {
            "title": title,
            "body": body,
            "state": "CLOSED" if closed else "OPEN",
            "labels": set(labels),
            "created": created or f"2026-01-01T00:00:{number % 60:02d}Z",
        }

    def issue(self, number: int) -> Issue:
        data = self.issues[number]
        return Issue(number, data["title"], data["body"], frozenset(data["labels"]), data["created"])

    def get_issue(self, number: int) -> Issue:
        return self.issue(number)

    def is_issue_open(self, number: int) -> bool:
        return number in self.issues and self.issues[number]["state"] == "OPEN"

    def labels(self, number: int) -> set[str]:
        if number not in self.issues:
            return set(self.pr_labels.get(number, set()))
        return set(self.issues[number]["labels"]) | self.pr_labels.get(number, set())

    def list_issues(self, label: str) -> list[Issue]:
        found = [self.issue(n) for n, d in self.issues.items() if label in d["labels"] and d["state"] == "OPEN"]
        return sorted(found, key=lambda issue: (issue.created_at, issue.number))

    def issues_with_key(self, key: str) -> list[tuple[Issue, bool]]:
        marker = re.compile(rf"<!-- signal-key: {re.escape(key)}(?::r\d+)? -->")
        return [(self.issue(n), d["state"] == "OPEN") for n, d in self.issues.items() if marker.search(d["body"])]

    def add_labels(self, number: int, *labels: str) -> None:
        if number not in self.issues:
            self.pr_labels.setdefault(number, set()).update(labels)
            return
        self.issues[number]["labels"].update(labels)

    def remove_labels(self, number: int, *labels: str) -> None:
        self.issues[number]["labels"].difference_update(labels)

    def comment(self, number: int, body: str) -> None:
        self.comments.append((number, body))

    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        self._next += 1
        self.seed(self._next, title, labels, body=body)
        return self._next

    def open_pr(self, branch: str, title: str, body: str, paths: list[str] | None = None) -> int:
        self.opened.append((branch, title, body))
        number = 500 + len(self.opened)
        self.pr_texts[number] = (title, body)
        self.prs[branch] = PullRequest(number, branch, checks_failing=False)
        return number

    def set_pr(self, number: int, title: str, body: str, paths: list[str] | None = None) -> None:
        self.rewritten = getattr(self, "rewritten", []) + [(number, title, body)]
        self.pr_texts[number] = (title, body)

    def get_pr(self, number: int) -> tuple[str, str]:
        return self.pr_texts.get(number, ("", ""))

    def pr_for_branch(self, branch: str) -> PullRequest | None:
        return self.prs.get(branch)

    def list_factory_prs(self) -> list[PullRequest]:
        return [pr for branch, pr in self.prs.items() if branch.startswith(FACTORY_BRANCH_PREFIX)]

    def repair_in_progress(self, branch: str) -> bool:
        return branch in self.running_repairs

    def issue_comments(self, number: int) -> list[str]:
        return [body for n, body in self.comments if n == number]


def valid_plan(size: str = "s") -> dict:
    """A plan that passes `plan.lint` with the permissive `LintEnv`."""
    plan = {
        "summary": "Do the thing.",
        "prior_art": [{"ref": "D-16", "stance": "agrees", "note": ""}],
        "approach": "Change foo.",
        "files": [{"path": "app/foo.py", "action": "modify", "change": "add bar", "symbols": ["baz"]}],
        "reuses_owners": [{"concept": "ranking", "owner": "app/rank.py:rank"}],
        "data_written": ["none: no persisted data"],
        "tests": [{"path": "tests/test_foo.py", "name": "test_bar", "asserts": "bar returns 1"}],
        "acceptance": ["bar returns 1"],
        "stop_conditions": ["baz is missing"],
    }
    if size == "m":
        plan["files"].append({"path": "app/qux.py", "action": "modify", "change": "wire bar"})
        plan["tasks"] = [
            {"id": "T1", "title": "foo", "files": ["app/foo.py"], "tests": ["tests/test_foo.py"]},
            {"id": "T2", "title": "qux", "files": ["app/qux.py"], "depends_on": ["T1"]},
        ]
    return plan
