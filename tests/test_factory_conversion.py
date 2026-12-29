from factory_fakes import FakeGitHub

from orca_factory import convert, labels

SAMPLE = """# Deferred Features

## DF-1: Captured thing

**Status:** captured
**Proposed feature:** Do captured thing.

## DF-2: Planned thing

**Status:** planned
**Proposed feature:** Do planned thing in two steps.

## DF-3: Partial thing

**Status:** partial — local path delivered; hosted path open
**Proposed feature:** Finish hosted path.

## DF-4: Rejected thing

**Status:** rejected
**Proposed feature:** No.

## DF-5: Duplicate thing

**Status:** duplicate
**Proposed feature:** Same as DF-1.

## DF-6: Promoted thing

**Status:** promoted — specified in specs/114
**Proposed feature:** Already specced.
"""


def _run(tmp_path, dry_run=False):
    path = tmp_path / "deferred.md"
    path.write_text(SAMPLE, encoding="utf-8")
    gh = FakeGitHub()
    return path, gh, convert.convert(gh, path, dry_run=dry_run)


def test_status_mapping():
    assert convert.target_label("captured") == labels.QUEUED
    assert convert.target_label("candidate") == labels.QUEUED
    assert convert.target_label("validated") == labels.QUEUED
    assert convert.target_label("partial — local path delivered") == labels.QUEUED
    assert convert.target_label("planned") == labels.PROPOSED
    for skipped in ("rejected", "duplicate", "promoted — specs/114", "converted (#3)"):
        assert convert.target_label(skipped) is None


def test_one_issue_per_convertible_record_and_records_marked(tmp_path):
    path, gh, report = _run(tmp_path)
    assert [r.record_id for r in report.created] == ["DF-1", "DF-2", "DF-3"]
    assert len(gh.issues) == 3
    text = path.read_text(encoding="utf-8")
    assert text.count("**Status:** converted") == 3
    assert "**Status:** rejected" in text and "**Status:** duplicate" in text
    assert "**Status:** promoted" in text


def test_planned_record_arrives_plan_ready_with_plan_comment(tmp_path):
    _, gh, report = _run(tmp_path)
    planned = next(r for r in report.created if r.record_id == "DF-2")
    assert gh.labels(planned.issue_number) == {labels.PROPOSED}
    assert "Do planned thing in two steps." in gh.issue_comments(planned.issue_number)[0]


def test_issue_body_carries_origin(tmp_path):
    _, gh, report = _run(tmp_path)
    assert "origin: deferred-features DF-1" in gh.issue(report.created[0].issue_number).body


def test_rerun_converts_nothing(tmp_path):
    path, gh, _ = _run(tmp_path)
    again = convert.convert(gh, path)
    assert again.created == [] and len(gh.issues) == 3


def test_dry_run_writes_nothing(tmp_path):
    path, gh, report = _run(tmp_path, dry_run=True)
    assert [r.record_id for r in report.planned] == ["DF-1", "DF-2", "DF-3"]
    assert not gh.issues
    assert path.read_text(encoding="utf-8") == SAMPLE


def test_known_records_expose_converted_issue_numbers(tmp_path):
    path, gh, report = _run(tmp_path)
    known = {r.record_id: r.issue_number for r in convert.known_records(path)}
    assert known["DF-1"] == report.created[0].issue_number
    assert known["DF-4"] is None
