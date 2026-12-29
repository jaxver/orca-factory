"""One-time conversion of deferred-features Markdown records into queue issues."""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from orca_factory import config, labels
from orca_factory.admission import footer

_TARGET_LABEL_RE, _KNOWN_RECORDS_RE = re.compile(r"[\s—:(-]+"), re.compile(r"issue #(\d+)")
DEFAULT_PATH = config.default_deferred_path()
_HEADER, _STATUS, _PROPOSED = re.compile(r"^## (DF-[^\s:]+): (.+)$", re.MULTILINE), re.compile(r"^\*\*Status:\*\*\s*(.*)$", re.MULTILINE), re.compile(r"^\*\*Proposed feature:\*\*\s*(.*)$", re.MULTILINE)
_QUEUE_STATUSES = {"captured", "candidate", "validated", "partial", "partially"}

@dataclass(frozen=True)
class Record:
    record_id: str
    title: str
    status: str
    body: str
    start: int
    end: int

@dataclass(frozen=True)
class Converted:
    record_id: str
    title: str
    label: str
    issue_number: int | None = None

@dataclass
class Report:
    planned: list[Converted]
    created: list[Converted]

def target_label(status: str) -> str | None:
    word = _TARGET_LABEL_RE.split(status.strip().lower(), maxsplit=1)[0]
    return labels.QUEUED if word in _QUEUE_STATUSES else (labels.PROPOSED if word == "planned" else None)

def parse_records(text: str) -> list[Record]:
    headers = list(_HEADER.finditer(text))
    return [Record(h.group(1), h.group(2).strip(), s.group(1).strip() if (s := _STATUS.search(body := text[h.start() : (end := headers[i + 1].start() if i + 1 < len(headers) else len(text))])) else "", body, h.start(), end) for i, h in enumerate(headers)]

def known_records(path: Path = DEFAULT_PATH):
    from orca_factory.admission import KnownRecord
    return [KnownRecord(r.record_id, r.title, int(m.group(1)) if (m := _KNOWN_RECORDS_RE.search(r.status)) else None) for r in parse_records(path.read_text(encoding="utf-8"))]

def convert(gh, path: Path = DEFAULT_PATH, dry_run: bool = False) -> Report:
    text = path.read_text(encoding="utf-8")
    planned = [(r, lbl) for r in parse_records(text) if (lbl := target_label(r.status)) is not None]
    report = Report([Converted(r.record_id, r.title, label) for r, label in planned], [])
    if dry_run:
        return report
    updated = text
    for record, label in reversed(planned):
        number = gh.create_issue(record.title, record.body.strip() + footer(f"deferred-features {record.record_id}"), [label])
        if label == labels.PROPOSED:
            plan_txt = m.group(1).strip() if (m := _PROPOSED.search(record.body)) else record.body.strip()
            gh.comment(number, f"{labels.CARRIED_PLAN_PREFIX} from {record.record_id}:\n\n{plan_txt}")
        updated = updated[: record.start] + _STATUS.sub(f"**Status:** converted (issue #{number})", record.body, count=1) + updated[record.end :]
        report.created.insert(0, Converted(record.record_id, record.title, label, number))
        path.write_text(updated, encoding="utf-8")
    return report

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Convert deferred-features records into queue issues.")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--path", type=Path, default=DEFAULT_PATH)
    args = parser.parse_args(argv)
    if args.dry_run:
        report = convert(None, args.path, dry_run=True)
        for item in report.planned:
            print(f"{item.record_id}\t{item.label}\t{item.title}")
        print(f"{len(report.planned)} convertible records", file=sys.stderr)
        return 0
    from orca_factory.github import build_github
    for item in convert(build_github(), args.path).created:
        print(f"{item.record_id}\t#{item.issue_number}\t{item.label}")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
