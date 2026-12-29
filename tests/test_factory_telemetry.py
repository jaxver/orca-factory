from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from orca_factory import telemetry
from orca_factory.telemetry import (
    DEFAULT_LEDGER_PATH,
    TelemetryEvent,
    format_kaizen_report,
    load_events,
    main,
    record_event,
    summarize_kaizen,
)


def _make_event(**overrides) -> TelemetryEvent:
    base = {
        "timestamp": "2026-12-20T12:00:00Z",
        "issue": 42,
        "stage": "implement",
        "harness": "codex",
        "model": "gpt-5",
        "outcome": "opened",
    }
    base.update(overrides)
    return TelemetryEvent(**base)


def test_default_ledger_path_points_to_cache() -> None:
    assert DEFAULT_LEDGER_PATH == Path.home() / ".cache/factory/telemetry.jsonl"


def test_record_and_load_round_trip_creates_parent_dirs(tmp_path: Path) -> None:
    ledger = tmp_path / "nested" / "dir" / "telemetry.jsonl"
    first = _make_event(
        issue=10,
        stage="plan",
        outcome="plan",
        wall_seconds=12.5,
        tokens_in=100,
        tokens_out=50,
    )
    second = _make_event(
        issue=11,
        stage="implement",
        model="claude-sonnet",
        outcome="failed",
        wall_seconds=90.25,
        tokens_in=1200,
        tokens_out=400,
        failure_class="timeout",
        human_touches=2,
    )

    record_event(first, ledger_path=ledger)
    record_event(second, ledger_path=ledger)

    loaded = load_events(ledger)
    assert loaded == [first, second]
    raw_lines = ledger.read_text(encoding="utf-8").splitlines()
    assert len(raw_lines) == 2
    assert json.loads(raw_lines[0])["wall_seconds"] == 12.5


def test_env_var_ledger_path_honoured_and_explicit_overrides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env_ledger = tmp_path / "env.jsonl"
    explicit_ledger = tmp_path / "explicit.jsonl"
    monkeypatch.setenv("FACTORY_TELEMETRY_PATH", str(env_ledger))

    env_event = _make_event(issue=1)
    explicit_event = _make_event(issue=2)

    record_event(env_event)
    record_event(explicit_event, ledger_path=explicit_ledger)

    assert load_events() == [env_event]
    assert load_events(explicit_ledger) == [explicit_event]


def test_load_events_missing_file_returns_empty(tmp_path: Path) -> None:
    assert load_events(tmp_path / "missing.jsonl") == []


def test_load_events_skips_corrupt_and_invalid_lines(tmp_path: Path) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    valid = _make_event(issue=7)
    lines = [
        "",
        "   ",
        "{not json",
        json.dumps([1, 2, 3]),
        json.dumps({"timestamp": "2026-12-20T12:00:00Z"}),
        json.dumps(
            {
                "timestamp": "2026-12-20T12:00:00Z",
                "issue": True,
                "stage": "plan",
                "harness": "codex",
                "model": "gpt-5",
                "outcome": "plan",
            }
        ),
        json.dumps(
            {
                "timestamp": "2026-12-20T12:00:00Z",
                "issue": 8,
                "stage": "plan",
                "harness": "codex",
                "model": "gpt-5",
                "outcome": "plan",
                "wall_seconds": "fast",
            }
        ),
        json.dumps(
            {
                "timestamp": valid.timestamp,
                "issue": valid.issue,
                "stage": valid.stage,
                "harness": valid.harness,
                "model": valid.model,
                "outcome": valid.outcome,
            }
        ),
    ]
    ledger.write_text("\n".join(lines) + "\n", encoding="utf-8")

    assert load_events(ledger) == [valid]


def test_load_events_filters_by_since_days(tmp_path: Path) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
    recent = _make_event(issue=1, timestamp="2026-12-24T12:00:00Z")
    boundary = _make_event(issue=2, timestamp="2026-12-18T12:00:00+00:00")
    naive_recent = _make_event(issue=3, timestamp="2026-12-23T12:00:00")
    old = _make_event(issue=4, timestamp="2026-12-18T11:59:59Z")
    bad_ts = _make_event(issue=5, timestamp="not-a-timestamp")
    for event in (recent, boundary, naive_recent, old, bad_ts):
        record_event(event, ledger_path=ledger)

    assert load_events(ledger, since_days=7, now=now) == [recent, boundary, naive_recent]
    assert len(load_events(ledger, since_days=None, now=now)) == 5


def test_record_event_best_effort_oserror_handling(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory", encoding="utf-8")
    impossible_ledger = blocker / "telemetry.jsonl"
    event = _make_event()

    record_event(event, ledger_path=impossible_ledger, best_effort=True)

    with pytest.raises(FileExistsError):
        record_event(event, ledger_path=impossible_ledger, best_effort=False)


def test_summarize_kaizen_empty() -> None:
    summary = summarize_kaizen([])
    assert summary == {
        "total_events": 0,
        "unique_issues": 0,
        "zero_human_touch_rate": 0.0,
        "total_wall_seconds": 0.0,
        "by_stage": {},
        "by_model": {},
        "top_failure_classes": [],
    }


def test_summarize_kaizen_outcomes_rates_and_ranking() -> None:
    events = [
        _make_event(issue=1, stage="plan", model="m1", outcome="plan", wall_seconds=10.0, tokens_in=10, tokens_out=5),
        _make_event(issue=1, stage="spec", model="m1", outcome="spec", wall_seconds=15.0, tokens_in=20, tokens_out=10),
        _make_event(issue=1, stage="implement", model="m2", outcome="opened", wall_seconds=25.0, tokens_in=30, tokens_out=15),
        _make_event(issue=2, stage="merge", model="m2", outcome="merged", wall_seconds=5.0),
        _make_event(issue=2, stage="check", model="m1", outcome="success", wall_seconds=2.0),
        _make_event(issue=2, stage="check", model="m1", outcome="ok", wall_seconds=3.0),
        _make_event(issue=2, stage="check", model="m1", outcome="pass", wall_seconds=4.0),
        _make_event(
            issue=3,
            stage="implement",
            model="m2",
            outcome="failed",
            wall_seconds=40.0,
            failure_class="flaky_test",
            human_touches=1,
        ),
        _make_event(
            issue=3,
            stage="implement",
            model="m2",
            outcome="aborted",
            wall_seconds=20.0,
            failure_class="flaky_test",
            human_touches=0,
        ),
        _make_event(
            issue=4,
            stage="implement",
            model="m1",
            outcome="timeout",
            wall_seconds=60.0,
            failure_class="ci_timeout",
            human_touches=0,
        ),
        _make_event(
            issue=4,
            stage="implement",
            model="m1",
            outcome="error",
            wall_seconds=10.0,
            failure_class="lint",
            human_touches=0,
        ),
        _make_event(
            issue=4,
            stage="implement",
            model="m1",
            outcome="error",
            wall_seconds=5.0,
            failure_class="lint",
            human_touches=0,
        ),
        _make_event(
            issue=4,
            stage="implement",
            model="m1",
            outcome="error",
            wall_seconds=15.0,
            failure_class="syntax",
            human_touches=0,
        ),
        _make_event(
            issue=4,
            stage="implement",
            model="m1",
            outcome="error",
            wall_seconds=1.0,
            failure_class="   ",
            human_touches=0,
        ),
    ]

    summary = summarize_kaizen(events)

    assert summary["total_events"] == 14
    assert summary["unique_issues"] == 4
    assert summary["zero_human_touch_rate"] == pytest.approx(0.75)
    assert summary["total_wall_seconds"] == pytest.approx(215.0)
    assert summary["by_stage"]["check"] == {
        "events": 3,
        "success": 3,
        "failure": 0,
        "wall_seconds": 9.0,
        "tokens_in": 0,
        "tokens_out": 0,
    }
    assert summary["by_stage"]["implement"] == {
        "events": 8,
        "success": 1,
        "failure": 7,
        "wall_seconds": 176.0,
        "tokens_in": 30,
        "tokens_out": 15,
    }
    assert summary["by_model"]["m1"] == {
        "events": 10,
        "success": 5,
        "failure": 5,
        "wall_seconds": 125.0,
        "tokens_in": 30,
        "tokens_out": 15,
    }
    assert summary["by_model"]["m2"] == {
        "events": 4,
        "success": 2,
        "failure": 2,
        "wall_seconds": 90.0,
        "tokens_in": 30,
        "tokens_out": 15,
    }
    assert summary["top_failure_classes"] == [
        {"failure_class": "flaky_test", "count": 2, "wasted_seconds": 60.0},
        {"failure_class": "ci_timeout", "count": 1, "wasted_seconds": 60.0},
        {"failure_class": "lint", "count": 2, "wasted_seconds": 15.0},
        {"failure_class": "syntax", "count": 1, "wasted_seconds": 15.0},
    ]


def test_format_kaizen_report_populated_and_empty() -> None:
    empty_text = format_kaizen_report(summarize_kaizen([]))
    assert "Events: 0" in empty_text
    assert "Zero-human-touch rate: 0.0%" in empty_text
    assert "(none)" in empty_text

    summary = summarize_kaizen(
        [
            _make_event(issue=1, stage="plan", model="gpt-5", outcome="plan", wall_seconds=12.0, tokens_in=50, tokens_out=20),
            _make_event(
                issue=2,
                stage="implement",
                model="claude",
                outcome="failed",
                wall_seconds=30.0,
                failure_class="timeout",
                human_touches=1,
            ),
        ]
    )
    text = format_kaizen_report(summary)
    assert "Events: 2" in text
    assert "Unique issues: 2" in text
    assert "Zero-human-touch rate: 50.0%" in text
    assert "plan: events=1 ok=1 fail=0 wall=12.0s tokens=50/20" in text
    assert "claude: events=1 ok=0 fail=1 wall=30.0s tokens=0/0" in text
    assert "timeout: count=1 wasted=30.0s" in text


def test_cli_report_json_and_text_with_days(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = tmp_path / "telemetry.jsonl"
    now = datetime.now(timezone.utc)
    recent_ts = (now - timedelta(days=1)).isoformat()
    old_ts = (now - timedelta(days=30)).isoformat()
    record_event(_make_event(issue=1, timestamp=recent_ts, outcome="merged", wall_seconds=10.0), ledger_path=ledger)
    record_event(_make_event(issue=2, timestamp=old_ts, outcome="failed", wall_seconds=50.0, failure_class="old"), ledger_path=ledger)

    exit_json = main(["report", "--days", "7", "--json", "--ledger", str(ledger)])
    assert exit_json == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_events"] == 1
    assert payload["unique_issues"] == 1
    assert payload["zero_human_touch_rate"] == 1.0
    assert payload["top_failure_classes"] == []

    exit_text = main(["report", "--ledger", str(ledger)])
    assert exit_text == 0
    output = capsys.readouterr().out
    assert "Events: 2" in output
    assert "old: count=1 wasted=50.0s" in output

    monkeypatch.delenv("FACTORY_TELEMETRY_PATH", raising=False)
    monkeypatch.setattr(telemetry, "DEFAULT_LEDGER_PATH", ledger)
    exit_default = main(["report", "--json"])
    assert exit_default == 0
    assert json.loads(capsys.readouterr().out)["total_events"] == 2
