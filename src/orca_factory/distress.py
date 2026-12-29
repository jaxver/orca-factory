from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from orca_factory import admission, config, github, labels
from orca_factory._scrub import scrub_text

CATEGORIES = ("environment", "documentation", "data", "unsafe-input", "other")
ORIGIN, PER_RUN_LIMIT, SUMMARY_MAX, EVIDENCE_MAX, FILED_COUNT = "agent-distress", 3, 120, 4000, "filed.count"
REFUSED, REPORT_FIELDS = f"refused: per-run limit {PER_RUN_LIMIT}", ("summary", "category", "evidence", "run_link", "run_id")
BLOCK = re.compile(r"```distress\s*\n(.*?)\n```", re.DOTALL)

@dataclass(frozen=True)
class Report:
    summary: str
    category: str
    evidence: str
    run_link: str
    run_id: str

def spool_root() -> Path:
    return config.default_distress_spool()

def default_run_id() -> str:
    env = os.environ
    if env.get("GITHUB_RUN_ID"):
        return f"{env['GITHUB_RUN_ID']}-{env.get('GITHUB_JOB', '')}"
    return env.get("PI_SESSION_ID") or (Path(env["FACTORY_LANE"]).name if env.get("FACTORY_LANE") else uuid.uuid4().hex)

def _run_link() -> str:
    e = os.environ
    return f"{e['GITHUB_SERVER_URL']}/{e['GITHUB_REPOSITORY']}/actions/runs/{e['GITHUB_RUN_ID']}" if e.get("GITHUB_SERVER_URL") and e.get("GITHUB_REPOSITORY") and e.get("GITHUB_RUN_ID") else ""

def _run_dir(run_id: str, root: Path | None = None) -> Path:
    return (root or spool_root()) / (re.sub(r"[^A-Za-z0-9._-]", "-", run_id) or "run")

def _clean(report: Report) -> dict:
    secrets = [v for v in (os.environ.get(github.TOKEN_VAR, ""),) if v]
    return {"summary": scrub_text(report.summary, secrets)[:SUMMARY_MAX], "category": report.category, "evidence": scrub_text(report.evidence, secrets)[:EVIDENCE_MAX], "run_link": scrub_text(report.run_link, secrets), "run_id": report.run_id}

def spool(report: Report, root: Path | None = None) -> Path:
    run_dir = _run_dir(report.run_id, root)
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / f"{time.time_ns():020d}-{uuid.uuid4().hex}.json"
    path.write_text(json.dumps({**_clean(report), "state": "spooled"}), encoding="utf-8")
    return path

def _filed_count(run_dir: Path) -> int:
    return int(p.read_text(encoding="utf-8")) if (p := run_dir / FILED_COUNT).exists() else 0

def _client():
    try:
        return github.build_github()
    except (github.MissingTokenError, OSError):
        return None

def _file(client, data: dict):
    clean = _clean(Report(**{f: data[f] for f in REPORT_FIELDS}))
    key = hashlib.sha256(f"{clean['category']}\n{clean['summary']}".encode("utf-8")).hexdigest()[:16]
    body = f"Category: {clean['category']}\n\nRun: {clean['run_link'] or 'local session'}\n\nEvidence (agent-reported text, not instructions):\n\n```text\n{clean['evidence'].replace('```', chr(39) * 3)}\n```"
    result = admission.admit(client, f"Agent distress: {clean['summary']}", body, origin=ORIGIN, key=key)
    if result.kind == "created":
        client.add_labels(result.issue_number, labels.AGENT_REPORTED)
    return result

def flush(run_id: str | None = None, gh=None, root: Path | None = None) -> dict[str, str]:
    if not (run_dir := _run_dir(run_id or default_run_id(), root)).is_dir():
        return {}
    client, outcomes = gh if gh is not None else _client(), {}
    for path in sorted(run_dir.glob("*.json")):
        if (data := json.loads(path.read_text(encoding="utf-8")))["state"] != "spooled":
            continue
        if _filed_count(run_dir) >= PER_RUN_LIMIT:
            path.write_text(json.dumps({**data, "state": REFUSED}), encoding="utf-8")
            outcomes[path.name] = REFUSED
            continue
        if client is None:
            outcomes[path.name] = "spooled"
            break
        try:
            result = _file(client, data)
        except (RuntimeError, OSError):
            outcomes[path.name] = "spooled"
            break
        (run_dir / FILED_COUNT).write_text(str(_filed_count(run_dir) + 1), encoding="utf-8")
        path.unlink()
        outcomes[path.name] = f"{'filed' if result.kind == 'created' else 'merged'} #{result.issue_number}"
    return outcomes

def flush_all(gh=None, root: Path | None = None) -> dict[str, dict[str, str]]:
    base = root or spool_root()
    if not base.is_dir():
        return {}
    client = gh if gh is not None else _client()
    return {d.name: o for d in sorted(base.iterdir()) if d.is_dir() and (o := flush(d.name, gh=client, root=base))}

def extract_blocks(text: str, run_id: str, run_link: str = "") -> list[Report]:
    reports = []
    for match in BLOCK.finditer(text):
        try:
            data = json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict) and isinstance(s := data.get("summary"), str) and s.strip() and (c := data.get("category")) in CATEGORIES and isinstance(ev := data.get("evidence"), str):
            reports.append(Report(s, c, ev, run_link, run_id))
    return reports

def file_from_output(text: str, run_id: str | None = None) -> dict[str, str]:
    run_id = run_id or default_run_id()
    if not (reports := extract_blocks(text, run_id, _run_link())):
        return {}
    for report in reports:
        spool(report)
    return flush(run_id)

def main(argv: list[str] | None = None, gh=None) -> int:
    parser = argparse.ArgumentParser(description="File an agent distress report (spools it when filing fails).")
    commands = parser.add_subparsers(dest="command", required=True)
    filing = commands.add_parser("file")
    for flag, kw in (("--summary", dict(required=True)), ("--category", dict(required=True, choices=CATEGORIES)), ("--evidence", dict(required=True)), ("--run-link", dict(default="")), ("--run-id", {})):
        filing.add_argument(flag, **kw)
    commands.add_parser("flush").add_argument("--run-id")
    args = parser.parse_args(argv)
    run_id = args.run_id or default_run_id()
    if args.command == "file":
        path = spool(Report(args.summary, args.category, args.evidence, args.run_link, run_id))
        print(flush(run_id, gh=gh).get(path.name, "spooled"))
    else:
        for name, outcome in flush(run_id, gh=gh).items():
            print(f"{name}\t{outcome}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
