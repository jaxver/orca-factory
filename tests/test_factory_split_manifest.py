"""Unit tests for planner-authored split manifests and DAG materialization."""

from __future__ import annotations

import pytest
from factory_fakes import FakeGitHub

from orca_factory import labels
from orca_factory.split_manifest import (
    AUTO_SPLIT_KINDS,
    SplitManifest,
    SplitSlice,
    materialize_manifest,
    render_split_proposal,
    topological_order,
    validate_manifest,
)


def _slice(
    slice_id: str,
    title: str = "Slice title",
    size: str = "s",
    body: str = "Do the slice.",
    slice_labels: list[str] | None = None,
    depends_on: list[str] | None = None,
) -> dict:
    item: dict = {"id": slice_id, "title": title, "size": size, "body": body}
    if slice_labels is not None:
        item["labels"] = slice_labels
    if depends_on is not None:
        item["depends_on"] = depends_on
    return item


def test_validate_manifest_valid_dag_and_auto_applicable_kinds():
    raw = {
        "slices": [
            _slice("s2", "Wire caller", size="m", depends_on=["s1"]),
            _slice("s1", "Extract helper", size="s", slice_labels=["area:core"]),
        ]
    }
    for kind in sorted(AUTO_SPLIT_KINDS):
        manifest, errors = validate_manifest(raw, kind=kind)
        assert errors == []
        assert manifest is not None
        assert manifest.kind == kind
        assert manifest.auto_applicable is True
        assert manifest.open_questions == ()
        assert [s.id for s in manifest.slices] == ["s2", "s1"]


def test_validate_manifest_auto_applicable_false_for_feature_or_open_questions():
    raw = {"slices": [_slice("a"), _slice("b", depends_on=["a"])]}
    feature_manifest, errors = validate_manifest(raw, kind="feature")
    assert errors == []
    assert feature_manifest is not None
    assert feature_manifest.auto_applicable is False

    raw_with_q = {
        "slices": [_slice("a"), _slice("b", depends_on=["a"])],
        "open_questions": ["Should we keep the legacy export?"],
    }
    q_manifest, errors = validate_manifest(raw_with_q, kind="refactor")
    assert errors == []
    assert q_manifest is not None
    assert q_manifest.auto_applicable is False
    assert q_manifest.open_questions == ("Should we keep the legacy export?",)


def test_validate_manifest_rejects_fewer_than_two_slices():
    for raw in ({}, {"slices": []}, {"slices": [_slice("only")]}, {"slices": "not-a-list"}):
        manifest, errors = validate_manifest(raw, kind="refactor")
        assert manifest is None
        assert errors


def test_validate_manifest_rejects_duplicate_ids():
    raw = {"slices": [_slice("dup", "First"), _slice("dup", "Second")]}
    manifest, errors = validate_manifest(raw, kind="refactor")
    assert manifest is None
    assert any("duplicate" in e.lower() for e in errors)


def test_validate_manifest_rejects_invalid_size():
    for bad_size in ("l", "xs", "", None, 1):
        raw = {"slices": [_slice("a", size=bad_size), _slice("b", size="s")]}
        manifest, errors = validate_manifest(raw, kind="bug")
        assert manifest is None
        assert any("size" in e.lower() for e in errors)


def test_validate_manifest_rejects_blank_required_fields():
    raw = {
        "slices": [
            {"id": "  ", "title": "t", "size": "s", "body": "b"},
            {"id": "b", "title": "", "size": "m", "body": "   "},
        ]
    }
    manifest, errors = validate_manifest(raw, kind="chore")
    assert manifest is None
    assert any("id" in e for e in errors)
    assert any("title" in e for e in errors)
    assert any("body" in e for e in errors)


def test_validate_manifest_rejects_unknown_and_self_dependency():
    raw = {
        "slices": [
            _slice("a", depends_on=["a"]),
            _slice("b", depends_on=["missing"]),
        ]
    }
    manifest, errors = validate_manifest(raw, kind="debt")
    assert manifest is None
    assert any("itself" in e for e in errors)
    assert any("unknown" in e for e in errors)


def test_validate_manifest_detects_two_and_three_node_cycles():
    two_cycle = {
        "slices": [
            _slice("a", depends_on=["b"]),
            _slice("b", depends_on=["a"]),
        ]
    }
    manifest, errors = validate_manifest(two_cycle, kind="refactor")
    assert manifest is None
    assert any("cycle" in e.lower() for e in errors)

    three_cycle = {
        "slices": [
            _slice("root"),
            _slice("a", depends_on=["c", "root"]),
            _slice("b", depends_on=["a"]),
            _slice("c", depends_on=["b"]),
        ]
    }
    manifest, errors = validate_manifest(three_cycle, kind="refactor")
    assert manifest is None
    assert any("cycle" in e.lower() and "a" in e and "b" in e and "c" in e for e in errors)


def test_topological_order_preserves_declaration_order_among_ready_nodes():
    raw = {
        "slices": [
            _slice("a", depends_on=["c"]),
            _slice("b"),
            _slice("c"),
            _slice("d"),
        ]
    }
    manifest, errors = validate_manifest(raw, kind="refactor")
    assert errors == []
    assert manifest is not None
    assert [s.id for s in topological_order(manifest)] == ["b", "c", "a", "d"]


def test_topological_order_raises_on_manual_cycle():
    cyclic = SplitManifest(
        kind="refactor",
        slices=(
            SplitSlice(id="x", title="X", size="s", body="X", depends_on=("y",)),
            SplitSlice(id="y", title="Y", size="s", body="Y", depends_on=("x",)),
        ),
    )
    with pytest.raises(ValueError, match="cycle"):
        topological_order(cyclic)


def test_materialize_manifest_creates_in_topo_order_injects_metadata_and_comments_parent():
    gh = FakeGitHub()
    gh.seed(42, "Big refactor", [labels.QUEUED], body="Parent body")
    parent = gh.get_issue(42)
    raw = {
        "slices": [
            _slice(
                "s3",
                "Finalize",
                size="m",
                body="Clean up old path.",
                slice_labels=["area:api", labels.APPROVED, labels.HUMAN, labels.SIZE_S, labels.QUEUED],
                depends_on=["s1", "s2"],
            ),
            _slice(
                "s1",
                "Extract core",
                size="s",
                body="Move core logic.\n\nOrigin: split-from #42",
                slice_labels=["area:core", "area:core"],
            ),
            _slice("s2", "Add adapter", size="s", body="Wrap core.", depends_on=["s1"]),
        ]
    }
    manifest, errors = validate_manifest(raw, kind="refactor")
    assert errors == []
    assert manifest is not None

    created = materialize_manifest(gh, parent, manifest)
    assert created == {"s1": 101, "s2": 102, "s3": 103}

    s1 = gh.get_issue(101)
    assert s1.title == "Extract core"
    assert s1.body.count("Origin: split-from #42") == 1
    assert "Depends on:" not in s1.body
    assert s1.labels == frozenset({labels.QUEUED, "area:core"})

    s2 = gh.get_issue(102)
    assert "Origin: split-from #42" in s2.body
    assert "Depends on: #101" in s2.body
    assert s2.labels == frozenset({labels.QUEUED})

    s3 = gh.get_issue(103)
    assert "Origin: split-from #42" in s3.body
    assert "Depends on: #101, #102" in s3.body
    assert s3.labels == frozenset({labels.QUEUED, "area:api"})
    assert labels.APPROVED not in s3.labels
    assert labels.HUMAN not in s3.labels

    parent_comments = gh.issue_comments(42)
    assert len(parent_comments) == 1
    summary = parent_comments[0]
    assert "#101" in summary
    assert "#102" in summary
    assert "#103" in summary
    assert "depends on #101, #102" in summary


def test_materialize_manifest_retry_after_partial_failure_does_not_duplicate_children():
    gh = FakeGitHub()
    gh.seed(42, "Big refactor", [labels.QUEUED], body="Parent body")
    parent = gh.get_issue(42)
    raw = {"slices": [_slice("s1"), _slice("s2", depends_on=["s1"])]}
    manifest, errors = validate_manifest(raw, kind="refactor")
    assert errors == [] and manifest is not None

    real_create = gh.create_issue
    calls = {"n": 0}

    def flaky_create(title, body, issue_labels):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("gh create failed")
        return real_create(title, body, issue_labels)

    gh.create_issue = flaky_create
    with pytest.raises(RuntimeError, match="gh create failed"):
        materialize_manifest(gh, parent, manifest)
    assert sorted(n for n in gh.issues if n != 42) == [101]

    created = materialize_manifest(gh, parent, manifest)
    assert created == {"s1": 101, "s2": 102}
    assert sorted(n for n in gh.issues if n != 42) == [101, 102]
    assert "Depends on: #101" in gh.get_issue(102).body


@pytest.mark.parametrize(
    "raw",
    [
        {"slices": [{**_slice("a"), "labels": "area:core"}, _slice("b")]},
        {"slices": [{**_slice("a"), "depends_on": "b"}, _slice("b")]},
        {"slices": [_slice("a"), _slice("b")], "open_questions": "why"},
        {"slices": ["not-a-mapping", _slice("b")]},
    ],
)
def test_validate_manifest_rejects_malformed_field_types(raw):
    manifest, errors = validate_manifest(raw, kind="refactor")
    assert manifest is None
    assert errors


def test_validate_manifest_rejects_non_mapping_raw():
    manifest, errors = validate_manifest([], kind="refactor")
    assert manifest is None
    assert errors == ["manifest must be a mapping"]


def test_render_split_proposal_includes_open_questions_only_when_not_auto_applicable():
    raw_q = {
        "slices": [
            _slice("s2", "Wire UI", size="m", depends_on=["s1"]),
            _slice("s1", "Add endpoint", size="s"),
        ],
        "open_questions": ["Confirm timeout value", "Confirm retry policy"],
    }
    manifest, errors = validate_manifest(raw_q, kind="feature")
    assert errors == []
    assert manifest is not None
    rendered = render_split_proposal(manifest)
    assert "s1" in rendered
    assert "s2" in rendered
    assert "depends on: `s1`" in rendered
    assert "Confirm timeout value" in rendered
    assert "Confirm retry policy" in rendered

    raw_auto = {
        "slices": [
            _slice("s1", "Part 1", size="s"),
            _slice("s2", "Part 2", size="s", depends_on=["s1"]),
        ]
    }
    auto_manifest, errors = validate_manifest(raw_auto, kind="bug")
    assert errors == []
    assert auto_manifest is not None
    auto_rendered = render_split_proposal(auto_manifest)
    assert "Open questions" not in auto_rendered
    assert "depends on: `s1`" in auto_rendered
