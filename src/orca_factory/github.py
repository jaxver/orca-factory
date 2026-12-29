"""`gh` CLI wrapper for the software factory. All writes use the bot token."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping

from orca_factory import pr_body as body_composer

_NUMBER_FROM_URL_RE = re.compile(r"/(\d+)\s*$")
TOKEN_VAR = "FACTORY_GH_TOKEN"
REPAIR_WORKFLOW = os.environ.get("FACTORY_REPAIR_WORKFLOW", "pr-review-loop.yml").strip() or "pr-review-loop.yml"
FACTORY_BRANCH_PREFIX, SPEC_BRANCH_PREFIX = "factory/issue-", "factory/spec-"
FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
SECRET_ENV_VARS = ("FACTORY_GH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN")
REPO_ROOT = Path(__file__).resolve().parents[2]
Runner = Callable[[list[str], "str | None"], str]

class MissingTokenError(RuntimeError):
    """The factory bot token is unavailable; no GitHub write may happen."""

class GhError(RuntimeError):
    pass

@dataclass(frozen=True)
class Issue:
    number: int
    title: str
    body: str
    labels: frozenset[str]
    created_at: str

@dataclass(frozen=True)
class PullRequest:
    number: int
    branch: str
    checks_failing: bool
    created_at: str = ""
    lanes_missing: bool = False
    labels: frozenset[str] = frozenset()

def bot_token(env: Mapping[str, str], credentials: Path, service_env: Path | None = None) -> str:
    if token := env.get(TOKEN_VAR, "").strip():
        return token
    for path in (credentials, service_env):
        if path is not None and path.is_file():
            for line in path.read_text(encoding="utf-8").splitlines():
                key, _, value = line.partition("=")
                if key.strip() == TOKEN_VAR and value.strip():
                    return value.strip().strip("'\"")
    raise MissingTokenError(f"{TOKEN_VAR} not set and not found in {' and '.join(str(p) for p in (credentials, service_env) if p is not None)}")

def sanitized_env(base: Mapping[str, str]) -> dict[str, str]:
    return {k: v for k, v in base.items() if k not in SECRET_ENV_VARS}

def subprocess_runner(token: str) -> Runner:
    env = {**os.environ, "GH_TOKEN": token}
    retries, backoff, primary_cap = int(os.environ.get("FACTORY_GH_RETRIES", "3")), float(os.environ.get("FACTORY_GH_BACKOFF_S", "15")), float(os.environ.get("FACTORY_GH_PRIMARY_WAIT_CAP_S", "1200"))
    def _primary_wait() -> float:
        probe = subprocess.run(["gh", "api", "rate_limit"], capture_output=True, text=True, env=env, check=False, timeout=120, cwd=REPO_ROOT)
        if probe.returncode != 0:
            return min(backoff * 8, primary_cap)
        try:
            return min(max(int(json.loads(probe.stdout)["resources"]["graphql"]["reset"]) - time.time(), backoff), primary_cap)
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            return min(backoff * 8, primary_cap)
    def run(args: list[str], input_text: str | None = None) -> str:
        error = ""
        for attempt in range(retries + 1):
            try:
                result = subprocess.run(["gh", *args], input=input_text, capture_output=True, text=True, env=env, check=False, timeout=120, cwd=REPO_ROOT)
            except subprocess.TimeoutExpired:
                error = f"gh timed out after 120s: {' '.join(args[:3])}"
                if attempt == retries:
                    raise GhError(error) from None
                wait_s = backoff * (attempt + 1)
                print(f"[gh-wait] gh {' '.join(args[:3])} timed out; retrying in {wait_s:.0f}s", file=sys.stderr, flush=True)
                time.sleep(wait_s)
                continue
            if result.returncode == 0:
                return result.stdout
            error = result.stderr.strip()
            secondary, primary = ("was submitted too quickly" in error) or ("secondary rate limit" in error.lower()), "API rate limit already exceeded" in error
            if (not secondary and not primary) or attempt == retries:
                raise GhError(f"gh {' '.join(args[:3])} failed: {error}")
            wait_s = backoff * (attempt + 1) if secondary else _primary_wait()
            print(f"[gh-wait] {'secondary' if secondary else 'primary'} rate limit on gh {' '.join(args[:3])}; sleeping {wait_s:.0f}s before retry", file=sys.stderr, flush=True)
            time.sleep(wait_s)
        raise GhError(f"gh {' '.join(args[:3])} failed: {error}")
    return run

def build_github() -> GitHub:
    return GitHub(subprocess_runner(bot_token(os.environ, REPO_ROOT / ".env.credentials", Path.home() / ".config" / "factory" / "env")))

def _number_from_url(output: str) -> int:
    if not (match := _NUMBER_FROM_URL_RE.search(output.strip())):
        raise GhError(f"cannot parse number from gh output: {output!r}")
    return int(match.group(1))

class GitHub:
    def __init__(self, runner: Runner):
        self._run = runner
    def _issue(self, item: dict) -> Issue:
        return Issue(item["number"], item["title"], item.get("body") or "", frozenset(lb["name"] for lb in item["labels"]), item["createdAt"])
    def _run_json(self, args: list[str], default: str = "[]"):
        return json.loads(self._run(args, None) or default)
    def issues_with_key(self, key: str) -> list[tuple[Issue, bool]]:
        marker = re.compile(rf"<!-- signal-key: {re.escape(key)}(?::r\d+)? -->")
        return [(self._issue(i), i["state"] == "OPEN") for i in self._run_json(["issue", "list", "--state", "all", "--limit", "5000", "--json", "number,title,body,labels,createdAt,state"]) if marker.search(i.get("body") or "")]
    def list_issues(self, label: str) -> list[Issue]:
        return sorted((self._issue(i) for i in self._run_json(["issue", "list", "--state", "open", "--label", label, "--limit", "200", "--json", "number,title,body,labels,createdAt"])), key=lambda i: (i.created_at, i.number))
    def get_issue(self, number: int) -> Issue:
        return self._issue(self._run_json(["issue", "view", str(number), "--json", "number,title,body,labels,createdAt"], "{}"))
    def is_issue_open(self, number: int) -> bool:
        return str(self._run_json(["issue", "view", str(number), "--json", "state"], "{}").get("state") or "").upper() == "OPEN"
    def issue_comments(self, number: int) -> list[str]:
        return [c["body"] for c in self._run_json(["issue", "view", str(number), "--json", "comments"], "{}").get("comments", [])]
    def add_labels(self, number: int, *labels: str) -> None:
        self._run(["issue", "edit", str(number), "--add-label", ",".join(labels)], None)
    def remove_labels(self, number: int, *labels: str) -> None:
        existing = {l["name"] for l in self._run_json(["issue", "view", str(number), "--json", "labels"], "{}").get("labels", [])}
        if present := [l for l in labels if l in existing]:
            self._run(["issue", "edit", str(number), "--remove-label", ",".join(present)], None)
    def comment(self, number: int, body: str) -> None:
        self._run(["issue", "comment", str(number), "--body", body], None)
    def create_issue(self, title: str, body: str, labels: list[str]) -> int:
        return _number_from_url(self._run(["issue", "create", "--title", title, "--body", body, *(a for l in labels for a in ("--label", l))], None))
    def open_pr(self, branch: str, title: str, body: str, paths: list[str] | None = None) -> int:
        if paths is not None:
            body_composer.require_compliant(body, paths)
        return _number_from_url(self._run(["pr", "create", "--head", branch, "--title", title, "--body", body, "--label", "automation"], None))
    def set_pr(self, number: int, title: str, body: str, paths: list[str] | None = None) -> None:
        if paths is not None:
            body_composer.require_compliant(body, paths)
        self._run(["pr", "edit", str(number), "--title", title, "--body", body], None)
    def get_pr(self, number: int) -> tuple[str, str]:
        data = self._run_json(["pr", "view", str(number), "--json", "title,body"], "{}")
        return data.get("title", ""), data.get("body", "")
    def _prs(self) -> list[dict]:
        return self._run_json(["pr", "list", "--state", "open", "--limit", "100", "--json", "number,headRefName,headRefOid,createdAt,labels"])
    def workflow_runs(self, workflow: str, limit: int = 8) -> list[dict]:
        return [r for r in self._run_json(["run", "list", "--workflow", workflow, "--limit", str(limit), "--json", "databaseId,event,conclusion,createdAt"]) if isinstance(r, dict)]
    def _head_runs(self, branch: str, head_sha: str) -> list[dict]:
        return [r for r in self._run_json(["run", "list", "--branch", branch, "--limit", "50", "--json", "headSha,conclusion"]) if r.get("headSha") == head_sha]
    def pr_for_branch(self, branch: str) -> PullRequest | None:
        return next((PullRequest(i["number"], branch, False) for i in self._prs() if i["headRefName"] == branch), None)
    def list_factory_prs(self) -> list[PullRequest]:
        out = []
        for item in self._prs():
            if not (branch := item["headRefName"]).startswith(FACTORY_BRANCH_PREFIX):
                continue
            runs = self._head_runs(branch, item["headRefOid"])
            pr_labels = frozenset(str(lb["name"]) for lb in (item.get("labels") or []) if isinstance(lb, dict) and isinstance(lb.get("name"), str))
            out.append(PullRequest(item["number"], branch, any(r.get("conclusion") in FAILURE_CONCLUSIONS for r in runs), item.get("createdAt") or "", not runs, pr_labels))
        return out
    def repair_in_progress(self, branch: str) -> bool:
        workflow = os.environ.get("FACTORY_REPAIR_WORKFLOW", "").strip() or REPAIR_WORKFLOW
        return bool(self._run_json(["run", "list", "--workflow", workflow, "--branch", branch, "--status", "in_progress", "--json", "databaseId"]))
