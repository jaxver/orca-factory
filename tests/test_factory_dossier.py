from orca_factory import dossier, github

DECISIONS = """# Decisions

## D-08 - Worker pool

Search runs in a pool of worker processes; each worker answers one search request at a time.

## D-16 - Search pruning

Incumbent seeding is not pursued. Dominance pruning of search states per lap bucket keeps the frontier small; the bound
prunes search states by lap, fuel and stint. Cached search results keyed by state.

## D-99 - Unrelated

Colour palette of the setup sheet.
""" + "".join(f"\n## D-{i} - Filler {i}\n\nUnrelated topic number {i} about palettes.\n" for i in range(20, 40))

DEFERRED = """# Deferred

## DF-2026-10-26-006: Reuse search work

**Status:** converted (issue #853)
**Triage note:** Prototype with the oracle test as exactness guard.

## DF-2026-10-26-007: Other

**Status:** captured
"""


def _repo(tmp_path):
    spec = tmp_path / "specs" / "016-example"
    spec.mkdir(parents=True, exist_ok=True)
    (spec / "decisions.md").write_text(DECISIONS)
    (spec / "spec.md").write_text("x")
    (tmp_path / "docs").mkdir(parents=True, exist_ok=True)
    (tmp_path / "docs" / "deferred-features.md").write_text(DEFERRED)
    (tmp_path / "docs" / "adr").mkdir(exist_ok=True)
    (tmp_path / "docs" / "adr" / "0044-domain-rules.md").write_text("Domain rules registry for governed data.")
    return tmp_path


BODY = """## DF-2026-10-26-006: Reuse search work
**Area:** performance
**Problem hypothesis:** Each search state starts from scratch; cached search results by state key would prune pruning work.
**Dependencies:** Spec 016 join and cache (D-15). See `docs/performance/missing.md` and `spike/016-example`.
---
origin: deferred-features DF-2026-10-26-006
"""


def _build(tmp_path, body=BODY, branches=None):
    return dossier.build(
        "Reuse search work between searches",
        body,
        _repo(tmp_path),
        branches=lambda root: branches or [],
        ahead=lambda root, name: 3,
    )


def test_overlapping_decision_must_be_cited_and_unrelated_one_is_not(tmp_path):
    d = _build(tmp_path)
    tokens = [token for token, _ in d.must_cite]
    assert "D-16" in tokens and "D-99" not in tokens
    assert "MUST ADDRESS" in d.text and "Incumbent seeding is not pursued" in d.text


def test_explicit_reference_is_cited_even_with_no_overlap(tmp_path):
    d = _build(tmp_path, body=BODY + "\nAlso decision D-99.")
    assert "D-99" in [t for t, _ in d.must_cite]


def test_df_entry_is_taken_from_the_current_file(tmp_path):
    d = _build(tmp_path)
    assert "Prototype with the oracle test as exactness guard." in d.text
    assert "DF-2026-10-26-007" not in d.text


def test_spec_directory_files_and_missing_referenced_files_are_listed(tmp_path):
    d = _build(tmp_path)
    assert "specs/016-example/" in d.text and "decisions.md" in d.text
    assert "docs/performance/missing.md: NOT FOUND" in d.text


def test_named_spike_branch_is_listed_with_commits_ahead(tmp_path):
    branches = [("spike/016-example", "2026-10-26", "layer split spike"), ("lane/x", "d", "s")]
    d = _build(tmp_path, branches=branches)
    assert "spike/016-example (2026-10-26): layer split spike; 3 commits ahead" in d.text
    assert "lane/x" not in d.text


def test_effort_guess_is_read_from_the_issue_body(tmp_path):
    assert _build(tmp_path, body=BODY + "\n**Effort guess:** L\n").effort == "l"
    assert _build(tmp_path, body=BODY + "\n**Effort guess:** m\n").effort == "m"
    assert _build(tmp_path, body=BODY).effort is None


def test_performance_area_is_detected(tmp_path):
    assert _build(tmp_path).perf is True
    assert _build(tmp_path, body=BODY.replace("performance", "ui")).perf is False


def test_dossier_is_bounded(tmp_path):
    repo = _repo(tmp_path)
    (repo / "specs" / "016-example" / "decisions.md").write_text(
        "\n".join(
            f"## D-{i:02d} - search state cache pruning bound fuel\n"
            + "search state cache pruning bound fuel lap\n" * 400
            for i in range(10, 40)
        )
    )
    d = dossier.build("search state cache pruning bound fuel", BODY, repo, branches=lambda r: [], ahead=lambda r, n: 0)
    assert len(d.text) <= dossier.MAX_CHARS and len(d.must_cite) <= dossier.MUST_CITE_LIMIT


def test_keyword_overlap_from_an_unnamed_spec_is_a_hint_never_an_obligation(tmp_path):
    body = BODY.replace("Spec 016 join and cache (D-15). See ", "See ").replace("`spike/016-example`", "nothing")
    d = _build(tmp_path, body=body)
    assert d.must_cite == ()
    assert "D-16 [related (keyword overlap only)]" in d.text and "MUST ADDRESS" not in d.text


def test_decisions_of_a_spec_the_issue_names_become_obligations(tmp_path):
    d = _build(tmp_path)
    assert "D-16" in [t for t, _ in d.must_cite]


def test_specs_path_reference_also_names_the_spec(tmp_path):
    body = BODY.replace("Spec 016", "specs/016-example/plan.md")
    assert "D-16" in [t for t, _ in _build(tmp_path, body=body).must_cite]


def test_related_branch_carries_its_diffstat(tmp_path):
    repo = _repo(tmp_path)
    d = dossier.build(
        "t",
        BODY,
        repo,
        branches=lambda r: [("spike/016-example", "2026-10-26", "spike")],
        ahead=lambda r, n: 1,
        stat=lambda r, n: "    search.py | 79 +++",
    )
    assert "search.py | 79 +++" in d.text


def test_a_named_decision_id_that_repeats_across_specs_binds_to_the_named_spec(tmp_path):
    repo = _repo(tmp_path)
    other = repo / "specs" / "113-other"
    other.mkdir()
    (other / "decisions.md").write_text("## D-16 - Unrelated fuel ledger\n\nCaution fractions per car.\n")
    d = dossier.build("t", BODY, repo, branches=lambda r: [], ahead=lambda r, n: 0)
    assert [loc for t, loc in d.must_cite if t == "D-16"] == ["specs/016-example/decisions.md: D-16 - Search pruning"]
    unnamed = BODY.replace("Spec 016 join and cache (D-15)", "see D-16")
    d = dossier.build("t", unnamed, repo, branches=lambda r: [], ahead=lambda r, n: 0)
    assert [loc for t, loc in d.must_cite if t == "D-16"] == ["specs/016-example/decisions.md: D-16 - Search pruning"]


def test_adr_frontmatter_is_not_part_of_the_dossier(tmp_path):
    repo = _repo(tmp_path)
    (repo / "docs" / "adr" / "0044-domain-rules.md").write_text(
        "---\nschemaVersion: 0.2.0\nfingerprint: abc\n---\n# ADR-0044\n\nSearch pruning state cache bound fuel lap.\n"
    )
    d = dossier.build("ADR-0044 search pruning state cache", BODY, repo, branches=lambda r: [], ahead=lambda r, n: 0)
    assert "ADR-0044" in d.text and "schemaVersion" not in d.text and "fingerprint" not in d.text


def test_deferral_lines_are_framed_as_history_not_gates(tmp_path):
    (tmp_path / "docs" / "product").mkdir(parents=True)
    (tmp_path / dossier.DEFERRED).write_text(
        "## DF-2026-01-01-001: Thing\n\n**Status:** captured\n**Triage note:** Reconsider when asked.\n",
        encoding="utf-8",
    )
    text = dossier._df_entry(tmp_path, "## DF-2026-01-01-001: Thing")
    assert "Reconsider when asked." in text and "not conditions to wait for" in text


def _repo_with_workflow(tmp_path):
    repo = _repo(tmp_path)
    workflows = repo / ".github" / "workflows"
    workflows.mkdir(parents=True, exist_ok=True)
    (workflows / "test-improver.yml").write_text("on: schedule\n")
    (workflows / "other.yml").write_text("on: push\n")
    return repo


RUNS = [
    {"createdAt": "2026-11-02T16:24:57Z", "event": "schedule", "conclusion": "failure", "databaseId": 41481231327},
    {"createdAt": "2026-11-01T13:40:19Z", "event": "schedule", "conclusion": "failure", "databaseId": 41312382256},
]


def test_named_workflow_carries_recent_run_outcomes(tmp_path):
    text = dossier.build(
        "Test Improver fails every scheduled run",
        "Problem: `.github/workflows/test-improver.yml` fails daily.",
        _repo_with_workflow(tmp_path),
        workflow_runs=lambda name: RUNS,
    ).text
    assert "## Recent CI runs of workflows named by the issue" in text
    assert "test-improver.yml: 2026-11-02T16:24:57Z schedule failure run 41481231327" in text
    assert "plan from these" in text


def test_workflow_evidence_is_absent_without_the_hook_or_the_file(tmp_path):
    body = "Problem: `.github/workflows/other.yml` fails."
    assert "Recent CI runs" not in dossier.build("t", body, _repo_with_workflow(tmp_path)).text
    assert (
        "Recent CI runs"
        not in dossier.build("t", body, _repo_with_workflow(tmp_path), workflow_runs=lambda name: []).text
    )


def test_run_lookup_failure_degrades_to_no_evidence(tmp_path):
    def boom(name):
        raise github.GhError("gh run list failed: token expired")

    assert "Recent CI runs" not in dossier.build(
        "t", "`.github/workflows/other.yml` fails.", _repo_with_workflow(tmp_path), workflow_runs=boom
    ).text
