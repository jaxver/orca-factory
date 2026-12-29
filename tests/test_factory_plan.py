import pytest
from factory_fakes import valid_plan

from orca_factory import plan
from orca_factory.plan import LintEnv


def _lint(p, size="s", **kw):
    return plan.lint(p, size=size, **kw)


def test_valid_plans_pass():
    assert _lint(valid_plan("s")) == []
    assert _lint(valid_plan("m"), size="m") == []


def test_free_text_plan_is_rejected():
    assert "structured" in _lint("just do it")[0]


@pytest.mark.parametrize(
    "key",
    [
        "summary",
        "approach",
        "prior_art",
        "files",
        "reuses_owners",
        "data_written",
        "tests",
        "acceptance",
        "stop_conditions",
    ],
)
def test_every_required_section_is_required(key):
    p = valid_plan("s")
    del p[key]
    assert any(f"plan.{key}" in e for e in _lint(p))


def test_size_m_requires_an_ordered_task_list():
    p = valid_plan("m")
    del p["tasks"]
    assert any("size m requires plan.tasks" in e for e in _lint(p, size="m"))


def test_tasks_must_cover_files_and_reference_known_paths_and_deps():
    p = valid_plan("m")
    p["tasks"][1]["files"] = ["app/unknown.py"]
    p["tasks"][1]["depends_on"] = ["T9"]
    errors = _lint(p, size="m")
    assert any("app/unknown.py, which is not in plan.files" in e for e in errors)
    assert any("depends_on unknown" in e for e in errors)
    assert any("app/qux.py is not covered by any task" in e for e in errors)


def test_duplicate_task_ids_rejected():
    p = valid_plan("m")
    p["tasks"][1]["id"] = "T1"
    assert any("unique" in e for e in _lint(p, size="m"))


def test_size_s_file_cap():
    p = valid_plan("s")
    p["files"] = [{"path": f"app/f{i}.py", "action": "modify", "change": "c"} for i in range(7)]
    assert any("size s allows at most" in e for e in _lint(p))


def test_must_cite_requires_a_prior_art_entry_naming_the_decision():
    p = valid_plan("s")
    errors = _lint(p, must_cite=[("D-17", "specs/016/decisions.md: D-17")])
    assert any("must address D-17" in e for e in errors)
    p["prior_art"].append({"ref": "specs/016/decisions.md D-17", "stance": "reopens", "note": "new lever"})
    assert _lint(p, must_cite=[("D-17", "x")]) == []


def test_must_cite_does_not_match_a_longer_id():
    p = valid_plan("s")
    p["prior_art"] = [{"ref": "D-170", "stance": "agrees", "note": ""}]
    assert any("must address D-17" in e for e in _lint(p, must_cite=[("D-17", "x")]))


def test_must_cite_is_not_discharged_by_a_none_found_stance():
    p = valid_plan("s")
    p["prior_art"] = [{"ref": "D-17", "stance": "none-found", "note": "looked, found nothing"}]
    errors = _lint(p, must_cite=[("D-17", "x")])
    assert any("must address D-17" in e and "none-found" in e for e in errors)
    p["prior_art"].append({"ref": "D-17", "stance": "not-applicable", "note": "that decision binds a different area"})
    assert _lint(p, must_cite=[("D-17", "x")]) == []


def test_non_agreeing_stance_needs_a_note_and_stance_must_be_known():
    p = valid_plan("s")
    p["prior_art"] = [{"ref": "D-16", "stance": "reopens", "note": ""}, {"ref": "X", "stance": "meh"}]
    errors = _lint(p)
    assert any("needs a note" in e for e in errors) and any("stance must be one of" in e for e in errors)


def test_paths_and_symbols_are_checked_against_the_checkout(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "app" / "qux.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    env = LintEnv.for_repo(tmp_path)
    assert _lint(valid_plan("m"), size="m", env=env) == []
    p = valid_plan("m")
    p["files"][0]["symbols"] = ["missing_fn"]
    p["files"][1]["path"] = "app/nope.py"
    p["tasks"][1]["files"] = ["app/nope.py"]
    p["files"].append({"path": "app/foo.py", "action": "create", "change": "x"})
    errors = _lint(p, size="m", env=env)
    assert any("symbol 'missing_fn' does not exist in app/foo.py" in e for e in errors)
    assert any("app/nope.py does not exist" in e for e in errors)
    assert any("app/foo.py already exists" in e for e in errors)


def test_create_needs_an_existing_parent_directory(tmp_path):
    p = valid_plan("s")
    p["files"] = [{"path": "missing/dir/new.py", "action": "create", "change": "x"}]
    assert any("parent directory" in e for e in _lint(p, env=LintEnv.for_repo(tmp_path)))


def _semantic_pilot_plan():
    """The real #2016 revise-stage plan shape: a new pilot package the plan creates."""
    p = valid_plan("m")
    package = [
        {"path": f"tools/dev/semantic_pilot/{name}", "action": "create", "change": "pilot part"}
        for name in ("__init__.py", "corpus.json", "run.py", "auto_ontology.py")
    ]
    runner = {"path": "tools/dev/run_auto_ontology_pilot.py", "action": "create", "change": "runner"}
    p["files"] = [
        *package,
        runner,
        {"path": "tools/dev/pilot_registry.py", "action": "modify", "change": "register the pilot"},
    ]
    p["tasks"] = [
        {"id": "T1", "title": "package", "files": [e["path"] for e in [*package, runner]]},
        {"id": "T2", "title": "register", "files": ["tools/dev/pilot_registry.py"], "depends_on": ["T1"]},
    ]
    p["manual_verification"] = ["Run python tools/dev/run_auto_ontology_pilot.py --dry-run and read the report."]
    return p


def test_a_package_directory_the_plan_creates_is_a_valid_parent(tmp_path):
    (tmp_path / "tools" / "dev").mkdir(parents=True)
    (tmp_path / "tools" / "dev" / "pilot_registry.py").write_text("x = 1\n")
    errors = _lint(_semantic_pilot_plan(), size="m", env=LintEnv.for_repo(tmp_path))
    assert not any("parent directory" in e for e in errors)
    assert not any("does not exist in the checkout" in e for e in errors)


def test_a_lone_create_under_a_directory_nobody_creates_still_fails(tmp_path):
    (tmp_path / "tools" / "dev").mkdir(parents=True)
    p = valid_plan("s")
    p["files"] = [{"path": "tools/dev/typo_dir/new.py", "action": "create", "change": "x"}]
    assert any("parent directory" in e for e in _lint(p, env=LintEnv.for_repo(tmp_path)))


def test_manual_verification_may_cite_paths_the_plan_creates(tmp_path):
    (tmp_path / "tools").mkdir()
    errors = _lint(_semantic_pilot_plan(), size="m", env=LintEnv.for_repo(tmp_path))
    assert not any(e.startswith("plan.manual_verification") for e in errors)
    p = _semantic_pilot_plan()
    p["manual_verification"].append("Check tools/dev/unrelated-report.md for the baseline.")
    assert any(
        e.startswith("plan.manual_verification") and "unrelated-report.md" in e
        for e in _lint(p, size="m", env=LintEnv.for_repo(tmp_path))
    )


def test_a_subpackage_of_a_package_the_plan_creates_is_a_valid_parent(tmp_path):
    (tmp_path / "tools" / "dev").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["files"] = [
        {"path": "tools/dev/pilot/__init__.py", "action": "create", "change": "package marker"},
        {"path": "tools/dev/pilot/sub/engine.py", "action": "create", "change": "engine"},
    ]
    errors = _lint(p, env=LintEnv.for_repo(tmp_path))
    assert not any("parent directory" in e for e in errors)


def test_two_creates_share_the_established_directory_even_when_the_name_is_a_typo(tmp_path):
    """The accepted trade-off: a misspelled package with two or more creates passes the lint; the
    executor creates the misspelled directory verbatim. Only lone creates stay typo-guarded."""
    (tmp_path / "tools" / "dev").mkdir(parents=True)
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["files"] = [
        {"path": "tools/dev/semantc_pilot/a.py", "action": "create", "change": "x"},
        {"path": "tools/dev/semantc_pilot/b.py", "action": "create", "change": "y"},
    ]
    assert not any("parent directory" in e for e in _lint(p, env=LintEnv.for_repo(tmp_path)))


def _fuzz_plan():
    """A plan shape with a cargo-fuzz scaffold the plan creates (manifest plus target), run by
    command and by ::test path."""
    p = valid_plan("m")
    fuzz = "src/native/core/fuzz"
    targets = f"{fuzz}/fuzz_targets/strategy_core_projector.rs"
    p["files"] = [
        {"path": f"{fuzz}/Cargo.toml", "action": "create", "change": "fuzz crate manifest"},
        {"path": targets, "action": "create", "change": "fuzz target"},
        {"path": "src/native/core/src/projector.rs", "action": "modify", "change": "reserve fix"},
    ]
    p["tests"] = [{"path": targets, "name": "check", "asserts": "reserve invariant holds"}]
    p["tasks"] = [
        {"id": "T1", "title": "target", "files": [f"{fuzz}/Cargo.toml", targets], "tests": [targets + "::check", "cargo +nightly-2026-08-08 fuzz run strategy_core_projector -- -max_total_time=300"]},
        {"id": "T2", "title": "fix", "files": [p["files"][2]["path"]], "depends_on": ["T1"]},
    ]
    return p


def test_a_task_may_run_tests_the_plan_creates_and_runner_commands(tmp_path):
    (tmp_path / "src/native/core/src").mkdir(parents=True)
    (tmp_path / "src/native/core/src/projector.rs").write_text("fn main() {}\n")
    errors = _lint(_fuzz_plan(), size="m", env=LintEnv.for_repo(tmp_path))
    assert errors == []


def test_task_test_entries_that_are_neither_runner_commands_nor_real_paths_still_fail(tmp_path):
    (tmp_path / "src/native/core/src").mkdir(parents=True)
    (tmp_path / "src/native/core/src/projector.rs").write_text("fn main() {}\n")
    p = _fuzz_plan()
    p["tasks"][0]["tests"] += ["run the whole suite for me please", "pytest tests/absent_suite.py"]
    errors = _lint(p, size="m", env=LintEnv.for_repo(tmp_path))
    assert any("runs test run the whole suite" in e for e in errors)
    assert any("runs test pytest tests/absent_suite.py" in e for e in errors)


def test_a_task_test_that_nobody_creates_and_nobody_has_still_fails(tmp_path):
    (tmp_path / "src/native/core/src").mkdir(parents=True)
    (tmp_path / "src/native/core/src/projector.rs").write_text("fn main() {}\n")
    p = _fuzz_plan()
    p["tasks"][0]["tests"].append("src/native/core/fuzz/fuzz_targets/absent_target.rs::check")
    errors = _lint(p, size="m", env=LintEnv.for_repo(tmp_path))
    assert any("absent_target.rs" in e for e in errors)


def test_a_test_directory_the_plan_creates_is_valid(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "app" / "qux.py").write_text("x = 1\n")
    p = valid_plan("m")
    p["files"].append({"path": "tests/pilot/test_pilot.py", "action": "create", "change": "pilot tests"})
    p["files"].append({"path": "tests/pilot/test_pilot_helpers.py", "action": "create", "change": "pilot helpers"})
    p["tests"][0]["path"] = "tests/pilot/test_pilot.py"
    p["tasks"][0]["tests"] = ["tests/pilot/test_pilot.py"]
    assert not any("directory of" in e for e in _lint(p, size="m", env=LintEnv.for_repo(tmp_path)))


def test_contract_files_require_contract_changes():
    p = valid_plan("s")
    p["files"][0]["path"] = "src/models/engineering.py"
    assert any("contract_changes" in e for e in _lint(p))
    p["contract_changes"] = ["EngineeringThing.x added; regenerate Contracts.g.cs"]
    assert _lint(p) == []


def test_performance_work_needs_a_number_in_acceptance():
    p = valid_plan("s")
    p["acceptance"] = ["it is faster"]
    assert any("measurable number" in e for e in _lint(p, perf=True))
    p["acceptance"] = ["8 h search at least 1.5x faster"]
    assert _lint(p, perf=True) == []


def test_rule_failures_run_only_on_an_otherwise_clean_plan():
    seen = []
    env = LintEnv(rule_failures=lambda md: seen.append(md) or ["FAIL plan-rules DR-1 not cited"])
    broken = valid_plan("s")
    del broken["tests"]
    assert not any("DR-1" in e for e in _lint(broken, env=env)) and seen == []
    assert _lint(valid_plan("s"), env=env) == ["FAIL plan-rules DR-1 not cited"]
    assert "## Data Written" in seen[0] and "## Acceptance Criteria" in seen[0] and "## Reuses owners" in seen[0]


def test_render_comment_keeps_the_plan_prefix_the_implementer_finds_plans_by():
    comment = plan.render_comment(valid_plan("m"), "bug", "m", {"verdict": "fixed", "changes": ["a"]})
    assert comment.startswith("**Plan** (kind: bug, size: m)")
    assert "T2. qux (after T1)" in comment and "## Plan review (fixed)" in comment


def test_custom_rule_failures_hook_runs_through_lint(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["data_written"] = ["`Thing.size`"]
    base = LintEnv.for_repo(tmp_path)
    hooked = LintEnv(
        base.exists,
        base.has_symbol,
        base.symbol_anywhere,
        lambda md: [] if "DR-X-1" in md else ["FAIL DR-X-1 plan does not cite it"],
    )
    errors = _lint(p, env=hooked)
    assert any("DR-X-1" in e and "does not cite it" in e for e in errors)
    p["acceptance"].append("DR-X-1: size stays within the governed set")
    assert not any("DR-X-1" in e for e in _lint(p, env=hooked))


def test_prose_symbols_and_non_code_files_are_not_looked_up(tmp_path):
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "wf.yml").write_text("on: push\n")
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["files"] = [
        {
            "path": ".github/wf.yml",
            "action": "modify",
            "change": "x",
            "symbols": ["concurrency (workflow key)", "cancel"],
        }
    ]
    assert _lint(p, env=LintEnv.for_repo(tmp_path)) == []


def test_render_tolerates_symbols_the_lint_tolerates():
    p = valid_plan("s")
    p["files"][0]["symbols"] = [123, "baz"]
    assert _lint(p) == []
    assert "[123, baz]" in plan.render_sections(p)


def test_manual_verification_is_rendered_apart_from_the_implementer_checks():
    p = valid_plan("s")
    p["manual_verification"] = ["throw-away PR cancel test"]
    body = plan.render_sections(p)
    assert "## Maintainer verification after merge (not for the implementer)" in body and "throw-away PR" in body


def test_a_task_may_run_existing_regression_suites_but_not_missing_ones(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "app" / "qux.py").write_text("x = 1\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_existing.py").write_text("")
    p = valid_plan("m")
    p["tasks"][0]["tests"] = ["tests/test_foo.py", "tests/test_existing.py"]
    env = LintEnv.for_repo(tmp_path)
    assert _lint(p, size="m", env=env) == []
    p["tasks"][0]["tests"].append("tests/test_nope.py")
    assert any("runs test tests/test_nope.py" in e for e in _lint(p, size="m", env=env))


def test_module_name_is_not_a_symbol_and_the_error_explains_new_ones(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["files"][0]["symbols"] = ["foo", "new_helper"]
    errors = _lint(p, env=LintEnv.for_repo(tmp_path))
    assert len(errors) == 1 and "new_helper" in errors[0] and "describe new ones in `change`" in errors[0]


def test_task_line_lists_a_path_once_even_when_it_is_both_a_file_and_a_test():
    p = valid_plan("m")
    p["tasks"][0]["files"] = ["app/foo.py", "tests/test_foo.py"]
    line = next(x for x in plan.render_sections(p).splitlines() if x.startswith("T1."))
    assert line.count("tests/test_foo.py") == 1


def test_a_symbol_defined_in_another_file_is_a_misassociation_not_a_hallucination(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "app" / "other.py").write_text("class Elsewhere: ...\n")
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    env = LintEnv.for_repo(tmp_path)
    p["files"][0]["symbols"] = ["Elsewhere"]
    assert _lint(p, env=env) == []
    p["files"][0]["symbols"] = ["Nowhere"]
    assert any("Nowhere" in e and "anywhere in the repository" in e for e in _lint(p, env=env))


def test_for_repo_default_rule_hook_returns_empty_without_validator(tmp_path):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "foo.py").write_text("def baz(): ...\n")
    (tmp_path / "tests").mkdir()
    p = valid_plan("s")
    p["data_written"] = ["`Thing.size`"]
    assert _lint(p, env=LintEnv.for_repo(tmp_path)) == []


def test_comment_paths_reads_the_files_section_of_a_rendered_plan():
    comment = plan.render_comment(valid_plan("m"), "bug", "m")
    assert plan.comment_paths(comment) == ["app/foo.py", "app/qux.py"]
    assert plan.comment_paths("**Plan** (kind: bug, size: m)\n\nfree text, no files section") == []


def test_overlaps_report_shared_paths_per_sibling_and_skip_disjoint_ones():
    siblings = {7: ["app/foo.py", "x.py"], 8: ["y.py"], 9: ["app/qux.py", "app/foo.py"]}
    assert plan.overlaps(["app/foo.py", "app/qux.py"], siblings) == {
        7: ["app/foo.py"],
        9: ["app/foo.py", "app/qux.py"],
    }


def test_overlaps_ignore_the_status_ledger_every_plan_updates():
    """Every plan touches deferred-features.md; listing it buried the real collisions (#879/#938 share a service)."""
    ledger = "docs/deferred-features.md"
    siblings = {7: [ledger, "app/foo.py"], 8: [ledger]}
    assert plan.overlaps([ledger, "app/foo.py"], siblings) == {7: ["app/foo.py"]}


def test_a_raw_files_path_renders_verbatim_so_overlap_matching_sees_the_same_paths():
    """Own overlap paths come from raw `plan.files` entries; sibling paths are re-parsed from the rendered
    `## Files` section. Rendering must not transform a path, or the textual comparison silently misses."""
    touched = valid_plan("s")
    touched["files"][0]["path"] = "app/View_Models/Odd-Cased_Path.py"
    touched["files"].append({"path": "app/View_Models/Odd-Cased_Path.py", "action": "modify", "change": "dup"})
    assert plan.comment_paths(plan.render_comment(touched, "bug", "s")) == ["app/View_Models/Odd-Cased_Path.py"]


def test_rendered_comment_lists_overlaps_before_the_review():
    comment = plan.render_comment(valid_plan("s"), "bug", "s", {"verdict": "pass"}, sibling_overlaps={7: ["app/foo.py"]})
    assert "## Overlaps (sequence these)\n\n- #7: `app/foo.py`" in comment
    assert comment.index("## Overlaps") < comment.index("## Plan review")
    assert "## Overlaps" not in plan.render_comment(valid_plan("s"), "bug", "s")


def test_manual_verification_citing_an_absolute_path_is_rejected():
    errors = plan.lint(
        {"summary": "s", "approach": "a", "reuses_owners": [{"concept": "c", "owner": "none: demo"}],
         "data_written": ["none: no persisted data"], "acceptance": ["tests pass"],
         "manual_verification": ["re-run the profile: REFETCH=1 python3 /tmp/ci_prof/profile.py"]},
        size="s",
    )
    assert any("outside the checkout" in e and "/tmp/ci_prof/profile.py" in e for e in errors)


def test_manual_verification_citing_a_missing_repo_path_is_rejected():
    env = plan.LintEnv(exists=lambda path: path != "docs/audits/gone.md")
    errors = plan.lint(
        {"summary": "s", "approach": "a", "reuses_owners": [{"concept": "c", "owner": "none: demo"}],
         "data_written": ["none: no persisted data"], "acceptance": ["tests pass"],
         "manual_verification": ["compare against docs/audits/gone.md"]},
        size="s",
        env=env,
    )
    assert any("does not exist in the checkout" in e and "docs/audits/gone.md" in e for e in errors)


def test_manual_verification_citing_a_real_repo_path_passes(tmp_path):
    (tmp_path / "docs" / "audits").mkdir(parents=True)
    (tmp_path / "docs" / "audits" / "here.md").write_text("x")
    errors = plan.lint(
        {"summary": "s", "approach": "a", "reuses_owners": [{"concept": "c", "owner": "none: demo"}],
         "data_written": ["none: no persisted data"], "acceptance": ["tests pass"],
         "manual_verification": ["skim docs/audits/here.md against the merged catalog"]},
        size="s",
        env=plan.LintEnv.for_repo(tmp_path),
    )
    assert not [e for e in errors if "manual_verification" in e]
