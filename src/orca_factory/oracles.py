"""Executable shift-left verification oracles for factory PR convergence."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal

RECORD_START = "<!-- verification-record:start -->"
RECORD_END = "<!-- verification-record:end -->"

_RECORD_BLOCK_RE = re.compile(
    re.escape(RECORD_START) + r"(.*?)" + re.escape(RECORD_END),
    re.DOTALL,
)
_SHA_LABEL_RE = re.compile(
    r"(?im)^[ \t>*-]*(?:verified[ _-](?:commit|sha)|head(?:[ _-]sha)?)[ \t]*[:=][ \t]*`?([0-9a-f]{7,40})`?(?![0-9a-zA-Z])"
)
_BACKTICK_RE = re.compile(r"`([^`\n]+)`")
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[\\/]")
_TRACKED_SUFFIXES = (".py", ".cs", ".rs", ".yml", ".yaml")

_RUST_ATTR_OR_COMMENT = (
    r"(?:\s+"
    r"|//[^\n]*"
    r"|/\*[\s\S]*?\*/"
    r"|#\[[^\]]*\]"
    r")*"
)
_CFG_TEST_FN_RE = re.compile(
    r"#\[cfg\(\s*test\s*\)\]"
    + _RUST_ATTR_OR_COMMENT
    + r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?(?:extern\s+(?:\"[^\"]*\"\s+)?)?fn\s+([A-Za-z_][A-Za-z0-9_]*)"
)
_KANI_PROOF_FN_RE = re.compile(
    r"#\[kani::proof\]"
    + _RUST_ATTR_OR_COMMENT
    + r"(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?(?:const\s+)?(?:extern\s+(?:\"[^\"]*\"\s+)?)?fn\s+([A-Za-z_][A-Za-z0-9_]*)"
)


@dataclass(frozen=True)
class OracleFinding:
    kind: str
    severity: Literal["fail", "warn"]
    target: str
    message: str


def _normalize_rel_path(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


def _extract_verification_record(pr_body: str) -> str | None:
    match = _RECORD_BLOCK_RE.search(pr_body)
    if match is None:
        return None
    return match.group(1)


def _sha_matches(recorded: str, expected: str) -> bool:
    rec = recorded.strip().lower()
    exp = expected.strip().lower()
    return rec == exp or exp.startswith(rec) or rec.startswith(exp)


def _is_candidate_repo_path(token: str) -> bool:
    if not token or any(ch.isspace() for ch in token):
        return False
    if token.startswith("/") or _WIN_ABS_RE.match(token):
        return False
    if "://" in token or "*" in token or "<" in token or ">" in token:
        return False
    return token.endswith(_TRACKED_SUFFIXES)


def verify_verification_record(
    pr_body: str,
    expected_head_sha: str,
    repo_root: Path,
) -> list[OracleFinding]:
    record = _extract_verification_record(pr_body)
    if record is None:
        return []
    findings: list[OracleFinding] = []
    expected = expected_head_sha.strip()
    if expected:
        for match in _SHA_LABEL_RE.finditer(record):
            recorded = match.group(1)
            if not _sha_matches(recorded, expected):
                findings.append(
                    OracleFinding(
                        kind="verification-record",
                        severity="fail",
                        target="verification-record",
                        message=f"recorded SHA {recorded} does not match expected head SHA {expected}",
                    )
                )
    root = repo_root.resolve()
    seen_paths: set[str] = set()
    for match in _BACKTICK_RE.finditer(record):
        token = match.group(1).strip()
        if not _is_candidate_repo_path(token):
            continue
        rel = _normalize_rel_path(token)
        if rel in seen_paths:
            continue
        seen_paths.add(rel)
        candidate = (root / rel).resolve()
        if not candidate.is_relative_to(root) or not candidate.exists():
            findings.append(
                OracleFinding(
                    kind="verification-record",
                    severity="fail",
                    target=rel,
                    message=f"path referenced in verification record does not exist: {rel}",
                )
            )
    return findings


def _is_workflow_path(rel_path: str) -> bool:
    parts = PurePosixPath(rel_path).parts
    return (
        len(parts) == 3
        and parts[0] == ".github"
        and parts[1] == "workflows"
        and parts[2].endswith((".yml", ".yaml"))
    )


def verify_workflow_changes(
    repo_root: Path,
    changed_paths: Sequence[str],
    *,
    workflow_scanner: Callable[..., tuple[object, Sequence[object]]] | None = None,
) -> list[OracleFinding]:
    findings: list[OracleFinding] = []
    if workflow_scanner is None:
        return findings
    actions_dir = repo_root / ".github" / "actions"
    workflows_dir = repo_root / ".github" / "workflows"
    for raw_path in changed_paths:
        rel = _normalize_rel_path(raw_path)
        if not _is_workflow_path(rel):
            continue
        full_path = repo_root / rel
        if not full_path.is_file():
            continue
        text = full_path.read_text(encoding="utf-8")
        try:
            _, gate_findings = workflow_scanner(
                text,
                rel,
                actions_dir=actions_dir,
                workflows_dir=workflows_dir,
            )
        except ValueError as exc:
            findings.append(
                OracleFinding(
                    kind="workflow-gate",
                    severity="fail",
                    target=rel,
                    message=str(exc),
                )
            )
            continue
        for finding in gate_findings:
            findings.append(
                OracleFinding(
                    kind="workflow-gate",
                    severity="fail",
                    target=f"{rel}:{finding.line}",
                    message=f"{finding.check}: {finding.text}",
                )
            )
    return findings


def _strip_rust_comments_and_strings(text: str) -> str:
    out: list[str] = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if ch == "/" and nxt == "/":
            end = text.find("\n", i + 2)
            if end == -1:
                out.append(" " * (n - i))
                break
            out.append(" " * (end - i) + "\n")
            i = end + 1
            continue
        if ch == "/" and nxt == "*":
            depth = 1
            i += 2
            out.append("  ")
            while i < n and depth > 0:
                if text[i] == "/" and i + 1 < n and text[i + 1] == "*":
                    depth += 1
                    out.append("  ")
                    i += 2
                elif text[i] == "*" and i + 1 < n and text[i + 1] == "/":
                    depth -= 1
                    out.append("  ")
                    i += 2
                elif text[i] == "\n":
                    out.append("\n")
                    i += 1
                else:
                    out.append(" ")
                    i += 1
            continue
        if ch == "r" and i + 1 < n and text[i + 1] in ('#', '"'):
            j = i + 1
            hashes = 0
            while j < n and text[j] == "#":
                hashes += 1
                j += 1
            if j < n and text[j] == '"':
                closer = '"' + ("#" * hashes)
                end = text.find(closer, j + 1)
                if end == -1:
                    out.append(" " * (n - i))
                    break
                segment = text[i : end + len(closer)]
                out.append("".join("\n" if c == "\n" else " " for c in segment))
                i = end + len(closer)
                continue
        if ch == '"':
            out.append(" ")
            i += 1
            while i < n:
                if text[i] == "\\" and i + 1 < n:
                    out.append("\n" if text[i + 1] == "\n" else "  ")
                    i += 2
                    continue
                if text[i] == '"':
                    out.append(" ")
                    i += 1
                    break
                out.append("\n" if text[i] == "\n" else " ")
                i += 1
            continue
        if ch == "'":
            if i + 2 < n and (text[i + 1] == "\\" or text[i + 2] == "'"):
                end = i + 2
                if text[i + 1] == "\\":
                    close = text.find("'", i + 2)
                    if close != -1 and close - i <= 10:
                        end = close
                if end < n and text[end] == "'":
                    segment = text[i : end + 1]
                    out.append("".join("\n" if c == "\n" else " " for c in segment))
                    i = end + 1
                    continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_src_dir(file_path: Path, repo_root: Path) -> Path:
    root = repo_root.resolve()
    resolved = file_path.resolve()
    for parent in resolved.parents:
        if parent.name == "src":
            return parent
        if parent == root:
            break
    return resolved.parent


def _extract_proof_bodies(text: str) -> list[tuple[str, int, str]]:
    stripped = _strip_rust_comments_and_strings(text)
    proofs: list[tuple[str, int, str]] = []
    for match in _KANI_PROOF_FN_RE.finditer(stripped):
        fn_name = match.group(1)
        brace_start = stripped.find("{", match.end())
        if brace_start == -1:
            continue
        depth = 0
        brace_end = -1
        for idx in range(brace_start, len(stripped)):
            if stripped[idx] == "{":
                depth += 1
            elif stripped[idx] == "}":
                depth -= 1
                if depth == 0:
                    brace_end = idx
                    break
        if brace_end == -1:
            continue
        line_no = stripped.count("\n", 0, match.start()) + 1
        proofs.append((fn_name, line_no, stripped[brace_start + 1 : brace_end]))
    return proofs


def _collect_cfg_test_fns(src_dir: Path, proof_file: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    proof_resolved = proof_file.resolve()
    for rs_file in sorted(src_dir.rglob("*.rs")):
        if rs_file.resolve() == proof_resolved:
            continue
        text = _strip_rust_comments_and_strings(rs_file.read_text(encoding="utf-8"))
        for match in _CFG_TEST_FN_RE.finditer(text):
            found.setdefault(match.group(1), rs_file)
    return found


def verify_kani_reachability(
    repo_root: Path,
    changed_paths: Sequence[str],
) -> list[OracleFinding]:
    findings: list[OracleFinding] = []
    root = repo_root.resolve()
    src_dirs = {
        _find_src_dir(root / _normalize_rel_path(path), root)
        for path in changed_paths
        if _normalize_rel_path(path).endswith(".rs")
    }
    for src_dir in sorted(src_dirs):
        for full_path in sorted(src_dir.rglob("*.rs")):
            text = full_path.read_text(encoding="utf-8")
            if "#[kani::proof]" not in text:
                continue
            rel = full_path.relative_to(root).as_posix()
            cfg_fns = _collect_cfg_test_fns(src_dir, full_path)
            for proof_name, line_no, body in _extract_proof_bodies(text):
                for fn_name, source_file in sorted(cfg_fns.items()):
                    name = re.escape(fn_name)
                    shadowed = re.search(rf"\blet\s+(?:mut\s+)?{name}\b", body)
                    call = re.search(rf"(?<![.\w]){name}\s*\(", body)
                    if not call or (shadowed and not re.search(rf"\b\w+\s*::\s*{name}\s*\(", body)):
                        continue
                    source_rel = source_file.resolve().relative_to(root).as_posix()
                    findings.append(
                        OracleFinding(
                            kind="kani-reachability",
                            severity="fail",
                            target=f"{rel}:{line_no}",
                            message=f"#[kani::proof] fn {proof_name} references #[cfg(test)] fn {fn_name} from {source_rel}",
                        )
                    )
    return findings


def run_executable_oracles(
    repo_root: Path,
    changed_paths: Sequence[str],
    *,
    pr_body: str = "",
    head_sha: str = "",
) -> list[OracleFinding]:
    return [
        *verify_verification_record(pr_body, head_sha, repo_root),
        *verify_workflow_changes(repo_root, changed_paths),
        *verify_kani_reachability(repo_root, changed_paths),
    ]


def format_oracle_report(findings: Sequence[OracleFinding]) -> str:
    if not findings:
        return ""
    lines = [f"[oracles] {len(findings)} finding(s):"]
    for finding in findings:
        lines.append(f"- [{finding.severity.upper()}] {finding.kind} ({finding.target}): {finding.message}")
    return "\n".join(lines)
