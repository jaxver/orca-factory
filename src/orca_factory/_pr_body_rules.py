"""Self-contained PR body section renderer and linter."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping

HUMAN_SECTIONS = (
    "What changed",
    "Why",
    "Decisions",
    "Affected behaviour",
    "Verification",
    "Not verified / risks",
    "Refs",
)
COMPACT_SECTIONS = ("What changed", "Why", "Verification")
GENERATED_START = "<!-- verification-record:start -->"
GENERATED_END = "<!-- verification-record:end -->"
GENERATED_BLOCK = re.compile(re.escape(GENERATED_START) + r".*?" + re.escape(GENERATED_END), re.S)
HEADING = re.compile(r"^## (?P<title>.+?)\s*$")
PLACEHOLDER = re.compile(r"<(describe|fill|todo|replace|placeholder|tbd|insert|paste)\b[^>]*>", re.I)
BARE_PLACEHOLDER = re.compile(r"\b(TODO|TBD)\b")
NOT_APPLICABLE = re.compile(r"^(n/?a|-)$", re.I)
EVIDENCE = (
    re.compile(r"`[^`\s][^`]*`"),
    re.compile(r"https?://\S+"),
    re.compile(r"[\w.-]+/[\w./-]*\.(?:py|cs|rs|ya?ml|md|ts|tsx|ps1|sh|json)\b"),
    re.compile(r"\brun\s*#?\d+\b|/runs/\d+", re.I),
    re.compile(r"\bcheck:\s*\S", re.I),
)
REFERENCE = (re.compile(r"#\d+\b"), re.compile(r"specs/\d{3}\b"), re.compile(r"\bADR-\d{4}\b", re.I))
NONE_REASON = re.compile(r"^none:\s*\S", re.I | re.M)
BUG_GUARD_LABELS = frozenset({"bug", "ci-failure"})
PERMANENT_GUARD_EVIDENCE = (
    re.compile(r"\btest_[A-Za-z0-9_]+\.py\b"),
    re.compile(r"\b[A-Za-z0-9_]+Tests\.cs\b"),
    re.compile(r"\bregression test\b", re.I),
    re.compile(r"\bcheck_[a-z0-9_]+\b"),
    re.compile(r"\bno-guard-possible:[ \t]*\S+", re.I),
)


def is_compact(paths: Iterable[str]) -> bool:
    names = [p.strip() for p in paths if p.strip()]
    return bool(names) and all(n.endswith(".md") for n in names)


def required_sections(paths: Iterable[str]) -> tuple[str, ...]:
    return COMPACT_SECTIONS if is_compact(paths) else HUMAN_SECTIONS


def human_text(body: str) -> str:
    return GENERATED_BLOCK.sub("", body)


def split_sections(text: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    known = {name.casefold(): name for name in HUMAN_SECTIONS}
    for line in text.splitlines():
        if match := HEADING.match(line):
            current = known.get(match.group("title").strip().casefold())
            if current is not None and current not in sections:
                sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines).strip() for name, lines in sections.items()}


def _section_problems(name: str, content: str) -> list[str]:
    if not content:
        return [f"{name}: section is empty."]
    if PLACEHOLDER.search(content) or BARE_PLACEHOLDER.search(content):
        return [f"{name}: template placeholder text is still present."]
    if name in ("Verification", "Refs") and NOT_APPLICABLE.match(content.strip()):
        return [f"{name}: N/A is not evidence; write the real reference or none: reason."]
    return []


def _verification_problems(content: str) -> list[str]:
    if any(p.search(content) for p in EVIDENCE):
        return []
    return ["Verification: names no evidence (a command in backticks, a CI run, a test path or a link)."]


def _refs_problems(content: str) -> list[str]:
    if any(p.search(content) for p in REFERENCE) or NONE_REASON.search(content):
        return []
    return ["Refs: needs an issue (#N), spec (specs/NNN), ADR (ADR-NNNN) or a line 'none: <reason>'."]


def lint(
    body: str,
    paths: Iterable[str],
    labels: Iterable[str] = (),
    baseline: Mapping[str, object] | None = None,
) -> list[str]:
    label_set = set(labels)
    exempt = baseline.get("exempt_labels", []) if baseline else []
    if isinstance(exempt, Iterable) and not isinstance(exempt, (str, bytes)) and set(exempt).intersection(label_set):
        return []
    if not body.strip():
        return ["Body is empty."]
    text = human_text(body)
    if GENERATED_START in text or GENERATED_END in text:
        return ["Unbalanced or misplaced verification-record marker outside the generated block."]
    paths_list = list(paths)
    required, sections, problems = required_sections(paths_list), split_sections(text), []
    for name in required:
        if name not in sections:
            problems.append(f"{name}: section is missing.")
            continue
        if section_issues := _section_problems(name, sections[name]):
            problems.extend(section_issues)
            continue
        if name == "Verification":
            problems.extend(_verification_problems(sections[name]))
        if name == "Refs":
            problems.extend(_refs_problems(sections[name]))
    if BUG_GUARD_LABELS.intersection(label_set) and not is_compact(paths_list):
        guard_text = "\n".join(sections.get(name, "") for name in ("Verification", "What changed", "Decisions"))
        if not any(p.search(guard_text) for p in PERMANENT_GUARD_EVIDENCE):
            problems.append(
                "Permanent guard: bug and ci-failure PRs must cite a regression test, check, or 'no-guard-possible: <reason>'."
            )
    for name, content in sections.items():
        if name not in required and content:
            problems.extend(_section_problems(name, content))
    return problems


def render_body(sections: Mapping[str, str], paths: Iterable[str] = ()) -> str:
    if unknown := (set(sections) - set(HUMAN_SECTIONS)):
        raise ValueError(f"unknown PR body section: {sorted(unknown)[0]}")
    names = required_sections(list(paths))
    return "\n".join(
        f"## {name}\n\n{sections.get(name, '').strip()}\n"
        for name in HUMAN_SECTIONS
        if name in names or sections.get(name)
    )
