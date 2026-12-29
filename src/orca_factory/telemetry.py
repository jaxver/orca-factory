"""Structured factory telemetry ledger and weekly Kaizen report CLI."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

DEFAULT_LEDGER_PATH = Path.home() / ".cache/factory/telemetry.jsonl"
ENV_LEDGER_PATH = "FACTORY_TELEMETRY_PATH"
SUCCESS_OUTCOMES = frozenset({"plan", "spec", "opened", "merged", "success", "ok", "pass", "ready", "review"})


@dataclass(frozen=True)
class TelemetryEvent:
    timestamp: str
    issue: int
    stage: str
    harness: str
    model: str
    outcome: str
    wall_seconds: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    failure_class: str = ""
    human_touches: int = 0


def _resolve_ledger_path(ledger_path: Path | None) -> Path:
    if ledger_path is not None:
        return ledger_path
    env_path = os.environ.get(ENV_LEDGER_PATH)
    return Path(env_path) if env_path else DEFAULT_LEDGER_PATH


def _as_int(value: Any, *, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("expected int")
    return value


def _as_float(value: Any, *, default: float | None = None) -> float:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("expected float")
    return float(value)


def _as_str(value: Any, *, default: str | None = None) -> str:
    if value is None and default is not None:
        return default
    if not isinstance(value, str):
        raise ValueError("expected str")
    return value


def _parse_event(line: str) -> TelemetryEvent | None:
    stripped = line.strip()
    if not stripped:
        return None
    try:
        raw = json.loads(stripped)
        if not isinstance(raw, dict):
            return None
        return TelemetryEvent(
            timestamp=_as_str(raw["timestamp"]),
            issue=_as_int(raw["issue"]),
            stage=_as_str(raw["stage"]),
            harness=_as_str(raw["harness"]),
            model=_as_str(raw["model"]),
            outcome=_as_str(raw["outcome"]),
            wall_seconds=_as_float(raw.get("wall_seconds"), default=0.0),
            tokens_in=_as_int(raw.get("tokens_in"), default=0),
            tokens_out=_as_int(raw.get("tokens_out"), default=0),
            failure_class=_as_str(raw.get("failure_class"), default=""),
            human_touches=_as_int(raw.get("human_touches"), default=0),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


def _to_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _write_event(path: Path, event: TelemetryEvent) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(asdict(event), sort_keys=True) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def record_event(
    event: TelemetryEvent,
    *,
    ledger_path: Path | None = None,
    best_effort: bool = True,
) -> None:
    path = _resolve_ledger_path(ledger_path)
    if best_effort:
        with contextlib.suppress(OSError):
            _write_event(path, event)
        return
    _write_event(path, event)


def load_events(
    ledger_path: Path | None = None,
    *,
    since_days: int | None = None,
    now: datetime | None = None,
) -> list[TelemetryEvent]:
    path = _resolve_ledger_path(ledger_path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    cutoff: datetime | None = None
    if since_days is not None:
        reference = _to_utc(now) if now is not None else datetime.now(timezone.utc)
        cutoff = reference - timedelta(days=since_days)
    events: list[TelemetryEvent] = []
    for line in text.splitlines():
        event = _parse_event(line)
        if event is None:
            continue
        if cutoff is not None:
            raw_ts = event.timestamp[:-1] + "+00:00" if event.timestamp.endswith("Z") else event.timestamp
            try:
                parsed_ts = _to_utc(datetime.fromisoformat(raw_ts))
            except ValueError:
                continue
            if parsed_ts < cutoff:
                continue
        events.append(event)
    return events


def _empty_bucket() -> dict[str, Any]:
    return {
        "events": 0,
        "success": 0,
        "failure": 0,
        "wall_seconds": 0.0,
        "tokens_in": 0,
        "tokens_out": 0,
    }


def _update_bucket(bucket: dict[str, Any], event: TelemetryEvent, *, is_success: bool) -> None:
    bucket["events"] += 1
    if is_success:
        bucket["success"] += 1
    else:
        bucket["failure"] += 1
    bucket["wall_seconds"] += event.wall_seconds
    bucket["tokens_in"] += event.tokens_in
    bucket["tokens_out"] += event.tokens_out


def summarize_kaizen(events: Sequence[TelemetryEvent]) -> dict[str, Any]:
    touches_by_issue: dict[int, int] = {}
    by_stage: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    failures: dict[str, dict[str, Any]] = {}
    total_wall_seconds = 0.0

    for event in events:
        is_success = event.outcome.strip().lower() in SUCCESS_OUTCOMES
        total_wall_seconds += event.wall_seconds
        touches_by_issue[event.issue] = touches_by_issue.get(event.issue, 0) + event.human_touches
        _update_bucket(by_stage.setdefault(event.stage, _empty_bucket()), event, is_success=is_success)
        _update_bucket(by_model.setdefault(event.model, _empty_bucket()), event, is_success=is_success)
        failure_class = event.failure_class.strip()
        if failure_class:
            entry = failures.setdefault(
                failure_class,
                {"failure_class": failure_class, "count": 0, "wasted_seconds": 0.0},
            )
            entry["count"] += 1
            entry["wasted_seconds"] += event.wall_seconds

    unique_issues = len(touches_by_issue)
    zero_touch_issues = sum(1 for touches in touches_by_issue.values() if touches == 0)
    zero_human_touch_rate = zero_touch_issues / unique_issues if unique_issues else 0.0
    top_failure_classes = sorted(
        failures.values(),
        key=lambda item: (-item["wasted_seconds"], -item["count"], item["failure_class"]),
    )

    return {
        "total_events": len(events),
        "unique_issues": unique_issues,
        "zero_human_touch_rate": zero_human_touch_rate,
        "total_wall_seconds": total_wall_seconds,
        "by_stage": {key: by_stage[key] for key in sorted(by_stage)},
        "by_model": {key: by_model[key] for key in sorted(by_model)},
        "top_failure_classes": top_failure_classes,
    }


def _format_buckets(heading: str, buckets: Mapping[str, Mapping[str, Any]]) -> list[str]:
    lines = [heading]
    if not buckets:
        lines.append("  (none)")
        return lines
    for name, stats in buckets.items():
        lines.append(
            f"  {name}: events={stats['events']} ok={stats['success']} fail={stats['failure']} "
            f"wall={stats['wall_seconds']:.1f}s tokens={stats['tokens_in']}/{stats['tokens_out']}"
        )
    return lines


def format_kaizen_report(summary: Mapping[str, Any]) -> str:
    rate_pct = summary["zero_human_touch_rate"] * 100.0
    lines = [
        "Factory Kaizen Report",
        f"Events: {summary['total_events']}",
        f"Unique issues: {summary['unique_issues']}",
        f"Zero-human-touch rate: {rate_pct:.1f}%",
        f"Total wall seconds: {summary['total_wall_seconds']:.1f}s",
    ]
    lines.extend(_format_buckets("By stage:", summary["by_stage"]))
    lines.extend(_format_buckets("By model:", summary["by_model"]))
    lines.append("Top failure classes:")
    top_failures = summary["top_failure_classes"]
    if not top_failures:
        lines.append("  (none)")
    else:
        for item in top_failures:
            lines.append(
                f"  {item['failure_class']}: count={item['count']} wasted={item['wasted_seconds']:.1f}s"
            )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Factory telemetry ledger and Kaizen reporting.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    report_parser = subparsers.add_parser("report", help="Print a Kaizen telemetry summary.")
    report_parser.add_argument("--days", type=int, default=None)
    report_parser.add_argument("--json", action="store_true", dest="as_json")
    report_parser.add_argument("--ledger", type=Path, default=None)
    args = parser.parse_args(argv)
    events = load_events(args.ledger, since_days=args.days)
    summary = summarize_kaizen(events)
    if args.as_json:
        print(json.dumps(summary, indent=2, sort_keys=True))
    else:
        print(format_kaizen_report(summary))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
