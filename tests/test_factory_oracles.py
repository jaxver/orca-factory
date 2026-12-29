from __future__ import annotations

from pathlib import Path

from orca_factory import oracles
from orca_factory.oracles import (
    RECORD_END,
    RECORD_START,
    OracleFinding,
    format_oracle_report,
    run_executable_oracles,
    verify_kani_reachability,
    verify_verification_record,
    verify_workflow_changes,
)


def _wrap_record(content: str) -> str:
    return f"Closes #1\n\n{RECORD_START}\n{content}\n{RECORD_END}\n"


def test_verification_record_skipped_without_markers(tmp_path: Path):
    body = "verified_sha: deadbeef\n`missing/file.py`\n"
    assert verify_verification_record(body, "abcdef0123456789", tmp_path) == []


def test_verification_record_sha_matching_and_mismatch(tmp_path: Path):
    full_sha = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    clean = _wrap_record(
        "\n".join(
            [
                f"Verified commit: {full_sha}",
                f"verified_sha: {full_sha[:12].upper()}",
                f"head_sha = `{full_sha[:7]}`",
                f"head: {full_sha}",
                "Verified commit: pending",
            ]
        )
    )
    assert verify_verification_record(clean, full_sha, tmp_path) == []

    mismatch = _wrap_record(
        "verified_sha: deadbeef\nhead_sha: 1111111\nhead: 2222222\n"
    )
    findings = verify_verification_record(mismatch, full_sha, tmp_path)
    assert len(findings) == 3
    assert all(f.kind == "verification-record" and f.severity == "fail" for f in findings)
    assert "deadbeef" in findings[0].message


def test_verification_record_empty_expected_sha_still_checks_paths(tmp_path: Path):
    body = _wrap_record("verified_sha: deadbeef\n`missing.py`\n")
    findings = verify_verification_record(body, "", tmp_path)
    assert len(findings) == 1
    assert findings[0].target == "missing.py"


def test_verification_record_path_checks_and_false_positive_guards(tmp_path: Path):
    for rel in ("app/a.py", "ui/B.cs", "native/c.rs", ".github/workflows/ci.yml"):
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("x", encoding="utf-8")

    body = _wrap_record(
        "\n".join(
            [
                "Existing: `app/a.py`, `ui/B.cs`, `native/c.rs`, `.github/workflows/ci.yml`",
                "Ignored: `tools/*.py`, `https://example.com/a.py`, `<placeholder.py>`, `/abs/file.py`, `C:\\win\\a.cs`",
                "Ignored cmd: `pytest tools/tests/nope.py`",
                "Ignored suffix: `README.md`, `notes.txt`",
                "Missing: `app/missing.py`, `app/missing.py`, `src/missing.rs`, `../escape.py`",
            ]
        )
    )
    findings = verify_verification_record(body, "", tmp_path)
    targets = [f.target for f in findings]
    assert targets == ["app/missing.py", "src/missing.rs", "../escape.py"]
    assert all(f.kind == "verification-record" and f.severity == "fail" for f in findings)


def test_verification_record_checks_yaml_paths(tmp_path: Path):
    body = _wrap_record("`missing.yaml`")
    findings = verify_verification_record(body, "", tmp_path)
    assert [finding.target for finding in findings] == ["missing.yaml"]


def test_workflow_changes_flags_gate_violations_and_ignores_clean_or_missing(tmp_path: Path):
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    clean_wf = wf_dir / "clean.yml"
    clean_wf.write_text(
        "\n".join(
            [
                "name: Clean",
                "on: push",
                "jobs:",
                "  check:",
                "    runs-on: [self-hosted, Linux, ARM64, devbox, linux-ci]",
                "    timeout-minutes: 10",
                "    steps:",
                "      - uses: actions/checkout@0123456789abcdef0123456789abcdef01234567",
                "      - name: Run check",
                "        run: python3 -m pytest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    bad_wf = wf_dir / "bad.yaml"
    bad_wf.write_text(
        "\n".join(
            [
                "name: Bad",
                "on: push",
                "jobs:",
                "  check:",
                "    runs-on: [self-hosted, Linux, ARM64, devbox, linux-ci]",
                "    timeout-minutes: 10",
                "    steps:",
                "      - uses: actions/checkout@v4",
                "      - name: Validate",
                "        continue-on-error: true",
                "        run: python3 -m pytest",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    nested_wf = wf_dir / "sub" / "ignored.yml"
    nested_wf.parent.mkdir()
    nested_wf.write_text("bad: [yaml", encoding="utf-8")

    changed = [
        ".github/workflows/clean.yml",
        ".github/workflows/bad.yaml",
        ".github/workflows/deleted.yml",
        ".github/workflows/sub/ignored.yml",
        "tools/factory/oracles.py",
    ]
    def fake_scanner(text, rel, *, actions_dir, workflows_dir):
        from types import SimpleNamespace

        if rel.endswith("bad.yaml"):
            return (
                None,
                [
                    SimpleNamespace(line=1, check="uses-not-sha-pinned", text="actions/checkout@v4"),
                    SimpleNamespace(line=2, check="continue-on-error-validation", text="continue-on-error: true"),
                ],
            )
        return (None, [])

    assert verify_workflow_changes(tmp_path, changed) == []
    findings = verify_workflow_changes(tmp_path, changed, workflow_scanner=fake_scanner)
    assert findings
    assert all(f.kind == "workflow-gate" and f.severity == "fail" for f in findings)
    assert all(f.target.startswith(".github/workflows/bad.yaml:") for f in findings)
    assert any("uses-not-sha-pinned" in f.message for f in findings)
    assert any("continue-on-error-validation" in f.message for f in findings)


def test_workflow_changes_reports_invalid_yaml(tmp_path: Path):
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "broken.yml").write_text("jobs: [unterminated\n", encoding="utf-8")

    def bad_scanner(text, rel, *, actions_dir, workflows_dir):
        raise ValueError("invalid YAML")

    findings = verify_workflow_changes(tmp_path, [".github/workflows/broken.yml"], workflow_scanner=bad_scanner)
    assert len(findings) == 1
    assert findings[0].kind == "workflow-gate"
    assert findings[0].target == ".github/workflows/broken.yml"


def test_kani_reachability_detects_cfg_test_fn_reference(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    sub = src / "sub"
    sub.mkdir(parents=True)
    (src / "lib.rs").write_text(
        "\n".join(
            [
                "pub fn prod_ok() -> usize { 1 }",
                "#[cfg(test)]",
                "#[inline]",
                "/// helper doc",
                "pub fn test_only_helper() -> usize { 2 }",
                "#[cfg(test)]",
                "mod tests {",
                "    fn mod_inner_fn() -> usize { 3 }",
                "}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (sub / "extra.rs").write_text(
        "#[cfg(test)]\nfn nested_test_fn() -> bool { true }\n",
        encoding="utf-8",
    )
    (src / "proofs.rs").write_text(
        "\n".join(
            [
                "#[kani::proof]",
                "fn calls_cfg_test() {",
                "    let _ = prod_ok();",
                "    let _ = test_only_helper();",
                "    let _ = nested_test_fn();",
                "}",
                "#[kani::proof]",
                "fn clean_proof() {",
                "    let _ = prod_ok();",
                "    let _ = mod_inner_fn();",
                "}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    findings = verify_kani_reachability(tmp_path, ["crate/src/proofs.rs"])
    assert len(findings) == 2
    assert all(f.kind == "kani-reachability" and f.severity == "fail" for f in findings)
    messages = " | ".join(f.message for f in findings)
    assert "test_only_helper" in messages and "nested_test_fn" in messages
    assert "mod_inner_fn" not in messages and "prod_ok" not in messages


def test_kani_reachability_ignores_comments_strings_methods_and_non_proof_files(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    src.mkdir(parents=True)
    (src / "helper.rs").write_text(
        "\n".join(
            [
                "#[cfg(test)]",
                "fn fake_hit() -> usize { 0 }",
                "#[cfg(test)]",
                "fn method_name() -> usize { 0 }",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    (src / "other.rs").write_text(
        "fn normal_fn() { fake_hit(); }\n",
        encoding="utf-8",
    )
    (src / "verify.rs").write_text(
        "\n".join(
            [
                "#[kani::proof]",
                "fn proof_ok(x: Foo) {",
                "    let s = \"fake_hit()\";",
                "    let _ = x.method_name();",
                "}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert verify_kani_reachability(tmp_path, ["crate/src/other.rs", "crate/src/verify.rs"]) == []


def test_kani_reachability_scans_non_proofs_rs_containing_attribute(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    src.mkdir(parents=True)
    (src / "lib.rs").write_text("#[cfg(test)]\nfn only_test() {}\n", encoding="utf-8")
    (src / "custom.rs").write_text("#[kani::proof]\nfn harness() { only_test(); }\n", encoding="utf-8")
    findings = verify_kani_reachability(tmp_path, ["crate/src/custom.rs"])
    assert len(findings) == 1
    assert findings[0].target == "crate/src/custom.rs:1"


def test_kani_scans_unchanged_proof_when_helper_changes(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    src.mkdir(parents=True)
    (src / "helper.rs").write_text("#[cfg(test)]\nfn helper() {}\n", encoding="utf-8")
    (src / "proofs.rs").write_text("#[kani::proof]\nfn proof() { helper(); }\n", encoding="utf-8")
    findings = verify_kani_reachability(tmp_path, ["crate/src/helper.rs"])
    assert len(findings) == 1
    assert findings[0].target == "crate/src/proofs.rs:1"


def test_kani_ignores_unrelated_local_with_helper_name(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    src.mkdir(parents=True)
    (src / "helper.rs").write_text("#[cfg(test)]\nfn helper() {}\n", encoding="utf-8")
    (src / "proofs.rs").write_text(
        "#[kani::proof]\nfn proof() { let helper = true; assert!(helper); }\n", encoding="utf-8"
    )
    assert verify_kani_reachability(tmp_path, ["crate/src/proofs.rs"]) == []


def test_kani_reachability_ignores_non_rust_files(tmp_path: Path):
    assert verify_kani_reachability(tmp_path, ["src/app.py"]) == []


def test_run_executable_oracles_combines_and_formats(tmp_path: Path):
    src = tmp_path / "crate" / "src"
    src.mkdir(parents=True)
    (src / "lib.rs").write_text("#[cfg(test)]\nfn boom() {}\n", encoding="utf-8")
    (src / "proofs.rs").write_text("#[kani::proof]\nfn p() { boom(); }\n", encoding="utf-8")
    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(
        "name: CI\non: push\njobs:\n  j:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n",
        encoding="utf-8",
    )
    body = _wrap_record("verified_sha: deadbeef\n`missing.py`\n")
    findings = run_executable_oracles(
        tmp_path,
        ["crate/src/proofs.rs", ".github/workflows/ci.yml"],
        pr_body=body,
        head_sha="1234567890abcdef",
    )
    kinds = {f.kind for f in findings}
    assert kinds == {"verification-record", "kani-reachability"}

    assert format_oracle_report([]) == ""
    report = format_oracle_report([OracleFinding("workflow-gate", "fail", "ci.yml:5", "github-hosted-runs-on: x")])
    assert "[oracles] 1 finding(s):" in report
    assert "[FAIL] workflow-gate (ci.yml:5): github-hosted-runs-on: x" in report
    assert oracles.RECORD_START == RECORD_START
