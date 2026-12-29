"""Queue admission with dedupe: the single entry point for new backlog items."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from orca_factory import labels

_NORMAL_RE, SIMILARITY = re.compile(r"[^a-z0-9]+"), 0.8

@dataclass(frozen=True)
class AdmissionResult:
    kind: str
    issue_number: int | None = None
    reason: str | None = None

@dataclass(frozen=True)
class KnownRecord:
    record_id: str
    title: str
    issue_number: int | None = None

def similar(left: str, right: str) -> bool:
    norm = lambda s: _NORMAL_RE.sub(" ", s.lower()).strip()
    return SequenceMatcher(None, norm(left), norm(right)).ratio() >= SIMILARITY

def footer(origin: str) -> str:
    return f"\n\n---\norigin: {origin}\n"

def _admit_keyed(gh, title, body, origin, initial_label, key: str) -> AdmissionResult:
    pattern = re.compile(rf"<!-- signal-key: {re.escape(key)}(?::r(\d+))? -->")
    hits = [(i, is_open, int(m.group(1) or 0)) for i, is_open in gh.issues_with_key(key) if (m := pattern.search(i.body))]
    if open_hits := [i for i, is_open, _ in hits if is_open]:
        target = min(open_hits, key=lambda i: i.number).number
        gh.comment(target, f"Further context from {origin}:\n\n{body}")
        return AdmissionResult("merged", target)
    marker = f"<!-- signal-key: {key} -->"
    if hits:
        latest, rev = max(i.number for i, _, _ in hits), max(r for _, _, r in hits) + 1
        marker, body = f"<!-- signal-key: {key}:r{rev} -->", f"Possible regression of #{latest}\n\n{body}"
    return AdmissionResult("created", gh.create_issue(title, f"{body}\n\n{marker}" + footer(origin), [initial_label]))

def admit(gh, title, body, origin, initial_label=labels.QUEUED, records=(), key=None) -> AdmissionResult:
    if key is not None:
        return _admit_keyed(gh, title, body, origin, initial_label, key)
    for label in sorted(labels.STATE_LABELS):
        for issue in gh.list_issues(label):
            if similar(issue.title, title):
                gh.comment(issue.number, f"Further context from {origin}:\n\n{body}")
                return AdmissionResult("merged", issue.number)
    for record in records:
        if similar(record.title, title):
            if record.issue_number is not None:
                gh.comment(record.issue_number, f"Further context from {origin}:\n\n{body}")
                return AdmissionResult("merged", record.issue_number)
            return AdmissionResult("skipped", reason=f"already recorded as {record.record_id}; awaiting conversion")
    return AdmissionResult("created", gh.create_issue(title, body + footer(origin), [initial_label]))

def main(argv: list[str] | None = None) -> int:
    import argparse
    from pathlib import Path

    from orca_factory import convert
    from orca_factory.github import build_github
    p = argparse.ArgumentParser(description="Admit a suggestion to the factory queue (dedupes first).")
    for flag, kw in (("--title", dict(required=True)), ("--body", dict(required=True)), ("--origin", dict(default="defer-skill")), ("--records", dict(type=Path, default=convert.DEFAULT_PATH)), ("--key", {})):
        p.add_argument(flag, **kw)
    args = p.parse_args(argv)
    r = admit(build_github(), args.title, args.body, args.origin, records=convert.known_records(args.records) if args.records.is_file() else [], key=args.key)
    print(f"{r.kind}\t{r.issue_number or ''}\t{r.reason or ''}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
