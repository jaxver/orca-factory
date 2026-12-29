"""Structured factory plan: schema, markdown rendering and the mechanical lint."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Mapping

from orca_factory import config, labels

_LAST_JSON_RE, _HAS_SYMBOL_RE, _LINT_RE = re.compile(r"\{"), re.compile(r"[.:#]"), re.compile(r"\d")
_IDENTIFIER, _FILE_LIKE = re.compile(r"^[A-Za-z_][\w.:#]*(\(\))?$"), re.compile(r"[\w./-]+\.(?:md|py|cs|json|ya?ml)\b")
_ABSOLUTE_PATH = re.compile(r"(?<![\w.])/(?:[\w.-]+/)+[\w.-]+\b")
_FILES_SECTION, _FILE_LINE = re.compile(r"^## Files\n\n(.*?)(?=\n\n## |\Z)", re.DOTALL | re.MULTILINE), re.compile(r"^- `([^`]+)`", re.MULTILINE)
SIZE_S_MAX_FILES = 6
STANCES = ("agrees", "extends", "reopens", "not-applicable", "none-found")
ACTIONS, CODE_SUFFIXES = ("create", "modify", "delete"), (".py", ".cs", ".ts", ".js", ".ps1", ".sh")
CONTRACT_PATHS = ("src/models/", "src/api/")
KINDS, SPEC_KINDS = ("bug", "feature", "improvement", "refactor", "performance", "chore"), ("feature", "improvement")
REJECTION_GROUNDS = ("already-implemented", "contradicts-decision", "premise-falsified", "duplicate")
OVERLAP_IGNORED, _RUNNER_COMMANDS = frozenset({config.default_deferred_path().as_posix()}), ("cargo", "python", "python3", "pytest")

SCHEMA_HELP = (
    'Final answer: ONE JSON object (in a ```json fence), shaped exactly like this:\n{"outcome": "plan" | "rejected" | "human" | "spec",\n "kind": "%s",\n "size": "s" | "m" | "l",\n "ground": "%s  (only when outcome is rejected)",\n "reason": "why, when outcome is rejected or human; for rejected: the verified evidence for the ground",\n "spec": {"why": "only for outcome spec: the product decision that makes a plan a guess",\n          "questions": ["only for outcome spec: each open product decision, answerable by the maintainer"],\n          "description": "only for outcome spec: the feature description to hand to /speckit.specify, from the issue"},\n "plan": {\n  "summary": "one paragraph: what changes for the user/system and why",\n  "prior_art": [{"ref": "ADR-0001 | specs/001-example/decisions.md | spike/example",\n                 "stance": "agrees | extends | reopens | not-applicable | none-found",\n                 "note": "what it decided and how this plan relates (required unless stance is agrees)"}],\n  "approach": "how it is built; name the seams and the owner of each rule",\n  "rejected_alternatives": ["option and the concrete reason it loses"],\n  "files": [{"path": "repo-relative", "action": "create | modify | delete", "change": "what changes",\n             "symbols": ["existing code identifiers you will touch (modify only); omit for config/docs files"]}],\n  "reuses_owners": [{"concept": "...", "owner": "module:symbol, or \'none: <why computed here>\'"}],\n  "interfaces": ["signatures and data shapes that cross a seam (new/changed function, DTO, message)"],\n  "data_written": ["`Entity.field` (ungoverned: reason)  |  none: no persisted data"],\n  "contract_changes": ["Python/C# DTO or serialized-shape changes; empty only when none"],\n  "tests": [{"path": "test file", "name": "test name", "asserts": "behavior it pins; written failing first"}],\n  "acceptance": ["outcomes the IMPLEMENTER can check unattended (tests, commands); performance work states a number"],\n  "manual_verification": ["checks only a maintainer can do after merge (live runs, throwaway PRs, other hosts)"],\n  "docs_to_update": ["decisions.md entry, deferred-features status, baseline doc, ..."],\n  "tasks": [{"id": "T1", "title": "...", "files": ["paths"], "tests": ["paths"], "depends_on": ["ids"]}],\n  "risks": ["..."],\n  "stop_conditions": ["when the implementer must stop and ask instead of continuing"]}}\nsize s = one focused change (at most %d files, tasks optional); size m = bounded multi-part change in one session\n(an ordered, dependency-aware `tasks` list is MANDATORY); size l = anything larger (no plan, outcome human).'
) % ("|".join(KINDS), "|".join(REJECTION_GROUNDS), SIZE_S_MAX_FILES)

def last_json(text: str, key: str) -> dict | None:
    decoder, found = json.JSONDecoder(), None
    for match in _LAST_JSON_RE.finditer(text):
        try:
            value, _ = decoder.raw_decode(text, match.start())
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict) and key in value:
            found = value
    return found

@dataclass(frozen=True)
class LintEnv:
    exists: Callable[[str], bool] = lambda path: True
    has_symbol: Callable[[str, str], bool] = lambda path, symbol: True
    symbol_anywhere: Callable[[str], bool] = lambda symbol: True
    rule_failures: Callable[[str], list[str]] = lambda markdown: []

    @classmethod
    def for_repo(cls, root: Path) -> "LintEnv":
        def has_symbol(path: str, symbol: str) -> bool:
            if not (target := root / path).is_file():
                return False
            tail = _HAS_SYMBOL_RE.split(symbol)[-1].strip("() ")
            return bool(re.search(r"\b" + re.escape(tail) + r"\b", target.read_text(encoding="utf-8", errors="replace")))
        def symbol_anywhere(symbol: str) -> bool:
            tail = _HAS_SYMBOL_RE.split(symbol)[-1].strip("() ")
            run = subprocess.run(["git", "grep", "-q", "-w", "-e", tail], cwd=root, capture_output=True, text=True, check=False, timeout=60)
            if run.returncode in (0, 1):
                return run.returncode == 0
            pattern, skip = re.compile(r"\b" + re.escape(tail) + r"\b"), {".git", ".venv", "node_modules", "bin", "obj"}
            return any(pattern.search(p.read_text(encoding="utf-8", errors="replace")) for p in root.rglob("*") if p.suffix in CODE_SUFFIXES and p.is_file() and not skip & set(p.parts))
        def rule_failures(markdown: str) -> list[str]:
            # Optional hook: projects with a domain rule validator can supply a custom LintEnv.rule_failures.
            del markdown
            return []
        return cls(lambda path: (root / path).exists(), has_symbol, symbol_anywhere, rule_failures)

def _text(plan: Mapping, key: str, errors: list[str]) -> str:
    if not isinstance(v := plan.get(key), str) or not v.strip():
        errors.append(f"plan.{key} is required (a non-empty string)")
        return ""
    return v.strip()

def _items(plan: Mapping, key: str, errors: list[str], *, required: bool, kind: type = dict) -> list:
    v = [] if plan.get(key, []) is None else plan.get(key, [])
    if not isinstance(v, list):
        errors.append(f"plan.{key} must be a list")
        return []
    if required and not v:
        errors.append(f"plan.{key} is required (at least one entry)")
    if any(not isinstance(item, kind) for item in v):
        errors.append(f"plan.{key} entries must be {'objects' if kind is dict else 'strings'}")
        return []
    return v

def _field(item: Mapping, key: str) -> str:
    return v.strip() if isinstance(v := item.get(key), str) else ""

def _lint_prior_art(plan, must_cite: Iterable[tuple[str, str]], errors: list[str]) -> None:
    refs: list[tuple[str, str]] = []
    for i, entry in enumerate(_items(plan, "prior_art", errors, required=True)):
        ref, stance = _field(entry, "ref"), _field(entry, "stance")
        refs.append((ref, stance))
        if not ref:
            errors.append(f"plan.prior_art[{i}] needs a ref")
        if stance not in STANCES:
            errors.append(f"plan.prior_art[{i}].stance must be one of {', '.join(STANCES)}")
        elif stance != "agrees" and not _field(entry, "note"):
            errors.append(f"plan.prior_art[{i}] ({ref or '?'}) needs a note for stance {stance!r}")
    for token, location in must_cite:
        if not any(re.search(r"(?<![\w-])" + re.escape(token) + r"(?![\w])", r, re.IGNORECASE) and s != "none-found" for r, s in refs):
            errors.append(f"plan.prior_art must address {token} ({location}): state agrees/extends/reopens, or not-applicable with the reason (none-found does not answer a surfaced decision)")

def _missing_parent(path: str, env: LintEnv, created: set[str]) -> bool:
    return "/" in path and not env.exists(d := path.rsplit("/", 1)[0]) and not any(o and (o == d or o.startswith(d + "/") or ((p := o.rsplit("/", 1)[0] if "/" in o else "") and d.startswith(p + "/"))) for o in created)

def _lint_files(files: list, size: str, env: LintEnv, errors: list[str], created: set[str]) -> list[str]:
    paths = []
    for i, entry in enumerate(files):
        if not (path := _field(entry, "path")):
            errors.append(f"plan.files[{i}] needs a path")
            continue
        paths.append(path)
        if (action := _field(entry, "action")) not in ACTIONS:
            errors.append(f"plan.files[{i}] ({path}) action must be one of {', '.join(ACTIONS)}")
        elif action == "create":
            if env.exists(path):
                errors.append(f"plan.files: {path} already exists; use action modify")
            elif _missing_parent(path, env, created - {path}):
                errors.append(f"plan.files: parent directory of {path} does not exist")
        elif not env.exists(path):
            errors.append(f"plan.files: {path} does not exist in the target checkout")
        elif action == "modify" and path.endswith(CODE_SUFFIXES):
            for sym in (entry.get("symbols") or []) if isinstance(entry.get("symbols"), list) else []:
                if isinstance(sym, str) and _IDENTIFIER.match(sym.strip()) and sym.strip() != Path(path).stem and not env.has_symbol(path, sym) and not env.symbol_anywhere(sym):
                    errors.append(f"plan.files: symbol {sym!r} does not exist in {path} or anywhere in the repository (`symbols` lists identifiers that already exist; describe new ones in `change`)")
        if not _field(entry, "change"):
            errors.append(f"plan.files[{i}] ({path}) needs a change description")
    if size == "s" and len(files) > SIZE_S_MAX_FILES:
        errors.append(f"plan lists {len(files)} files; size s allows at most {SIZE_S_MAX_FILES} (use size m with tasks)")
    return paths

def _lint_tests(tests: list, env: LintEnv, errors: list[str], created: set[str]) -> list[str]:
    paths = []
    for i, entry in enumerate(tests):
        if not (path := _field(entry, "path")):
            errors.append(f"plan.tests[{i}] needs a path")
            continue
        paths.append(path)
        if not _field(entry, "asserts"):
            errors.append(f"plan.tests[{i}] ({path}) needs an 'asserts' description")
        if path not in created and _missing_parent(path, env, created):
            errors.append(f"plan.tests: directory of {path} does not exist")
    return paths

def _lint_manual_verification(plan, env: LintEnv, errors: list[str], created: set[str]) -> None:
    for item in _items(plan, "manual_verification", errors, required=False, kind=str):
        for m in _ABSOLUTE_PATH.finditer(item):
            errors.append(f"plan.manual_verification cites '{m.group(0)}', outside the checkout: it will not exist at verification time; reference an in-repo path or the command that recreates it")
        for ref in sorted({m for m in _FILE_LIKE.findall(item) if "/" in m and not m.startswith("/")}):
            if not env.exists(ref) and ref not in created:
                errors.append(f"plan.manual_verification cites '{ref}', which does not exist in the checkout; fix the path or say how the step recreates it")

def _test_resolves(path: str, known: set[str], created: set[str], env: LintEnv) -> bool:
    return path in known or (target := path.split("::", 1)[0]) in created or env.exists(target)

def _lint_tasks(plan, size: str, file_paths: list[str], test_paths: list[str], env: LintEnv, errors: list[str], created: set[str]) -> None:
    tasks = _items(plan, "tasks", errors, required=size == "m")
    if size == "m" and len(tasks) < 2:
        errors.append("size m requires plan.tasks: an ordered list of at least 2 tasks")
    ids = [_field(t, "id") for t in tasks]
    if len(set(ids)) != len(ids) or "" in ids:
        errors.append("plan.tasks ids must be unique and non-empty")
    known, covered = set(file_paths) | set(test_paths), set()
    for task in tasks:
        label = _field(task, "id") or "?"
        if not _field(task, "title"):
            errors.append(f"plan.tasks {label} needs a title")
        tfiles, ttests = [p for p in task.get("files") or [] if isinstance(p, str)], [p for p in task.get("tests") or [] if isinstance(p, str)]
        if not tfiles and not ttests:
            errors.append(f"plan.tasks {label} must name files or tests")
        errors.extend(f"plan.tasks {label} references {p}, which is not in plan.files or plan.tests" for p in tfiles if p not in known)
        for path in ttests:
            tokens = path.split()
            if not _test_resolves(path, known, created, env) and not (tokens and tokens[0] in _RUNNER_COMMANDS and all(_test_resolves(t, known, created, env) for t in tokens if "/" in t or t.endswith(".py"))):
                errors.append(f"plan.tasks {label} runs test {path}, which is not in plan.tests and does not exist")
        covered.update(tfiles + ttests)
        errors.extend(f"plan.tasks {label} depends_on unknown or self id {d!r}" for d in task.get("depends_on") or [] if d not in ids or d == label)
    if size == "m":
        errors.extend(f"plan.files: {p} is not covered by any task" for p in sorted(set(file_paths) - covered))

def lint(plan: object, *, size: str, env: LintEnv | None = None, must_cite: Iterable[tuple[str, str]] = (), perf: bool = False) -> list[str]:
    env = env or LintEnv()
    if not isinstance(plan, dict):
        return ["plan must be a structured object (see the schema), not free text"]
    errors: list[str] = []
    _text(plan, "summary", errors)
    _text(plan, "approach", errors)
    _lint_prior_art(plan, must_cite, errors)
    files = _items(plan, "files", errors, required=True)
    created = {p for e in files if _field(e, "action") == "create" and (p := _field(e, "path"))}
    file_paths = _lint_files(files, size, env, errors, created)
    test_paths = _lint_tests(_items(plan, "tests", errors, required=True), env, errors, created)
    for entry in _items(plan, "reuses_owners", errors, required=True):
        if not _field(entry, "concept") or not _field(entry, "owner"):
            errors.append("plan.reuses_owners entries need a concept and an owner (or 'none: <why>')")
    for key in ("data_written", "acceptance", "stop_conditions"):
        _items(plan, key, errors, required=True, kind=str)
    for key in ("rejected_alternatives", "interfaces", "docs_to_update", "risks", "manual_verification"):
        _items(plan, key, errors, required=False, kind=str)
    _lint_manual_verification(plan, env, errors, created)
    if not _items(plan, "contract_changes", errors, required=False, kind=str) and any(m in p for p in file_paths for m in CONTRACT_PATHS):
        errors.append("plan touches a domain model or generated contract file: list plan.contract_changes (Python and C# shape)")
    if perf and not any(_LINT_RE.search(item) for item in (plan.get("acceptance") or []) if isinstance(item, str)):
        errors.append("performance work: plan.acceptance must state a measurable number (target or minimum gain)")
    _lint_tasks(plan, size, file_paths, test_paths, env, errors, created)
    return errors if errors else env.rule_failures(render_sections(plan))

def comment_paths(comment: str) -> list[str]:
    return sorted(set(_FILE_LINE.findall(s.group(1)))) if (s := _FILES_SECTION.search(comment)) else []

def overlaps(paths: Iterable[str], siblings: Mapping[int, Iterable[str]]) -> dict[int, list[str]]:
    mine = set(paths) - OVERLAP_IGNORED
    return {n: shared for n, theirs in siblings.items() if (shared := sorted(mine & set(theirs)))}

def _bullets(items: Iterable[str]) -> str:
    return "\n".join(f"- {item}" for item in items) or "- none"

def _review_section(heading: str, review: Mapping) -> str:
    changes = [str(c) for c in review.get("changes") or []]
    return f"\n\n## {heading} ({review.get('verdict') or 'pass'})\n\n" + (_bullets(changes) if changes else "- no changes needed")

def render_sections(plan: Mapping) -> str:
    files = [f"`{e.get('path', '')}` ({e.get('action', '')})" + (f" [{', '.join(str(s) for s in syms)}]" if isinstance(syms := e.get("symbols"), list) and syms else "") + f": {e.get('change', '')}" for e in plan.get("files") or []]
    parts = [f"## Summary\n\n{plan.get('summary', '')}", "## Prior art\n\n" + _bullets(f"`{e.get('ref', '')}` ({e.get('stance', '')}): {e.get('note', '')}".rstrip(": ") for e in plan.get("prior_art") or []), f"## Approach\n\n{plan.get('approach', '')}"]
    if plan.get("rejected_alternatives"):
        parts.append("## Rejected alternatives\n\n" + _bullets(plan["rejected_alternatives"]))
    parts.extend(["## Files\n\n" + _bullets(files), "## Reuses owners\n\n" + _bullets(f"`{e.get('concept', '')}` -> {e.get('owner', '')}" for e in plan.get("reuses_owners") or [])])
    if plan.get("interfaces"):
        parts.append("## Interfaces\n\n" + _bullets(plan["interfaces"]))
    parts.extend([
        "## Data Written\n\n" + _bullets(plan.get("data_written") or []),
        "## Contract changes\n\n" + _bullets(plan.get("contract_changes") or []),
        "## Tests (write first, see them fail)\n\n" + _bullets(f"`{e.get('path', '')}`{' :: ' + e['name'] if e.get('name') else ''}: {e.get('asserts', '')}" for e in plan.get("tests") or []),
        "## Acceptance Criteria\n\n" + _bullets(plan.get("acceptance") or []),
    ])
    if plan.get("manual_verification"):
        parts.append("## Maintainer verification after merge (not for the implementer)\n\n" + _bullets(plan["manual_verification"]))
    if plan.get("docs_to_update"):
        parts.append("## Docs to update\n\n" + _bullets(plan["docs_to_update"]))
    if plan.get("tasks"):
        parts.append("## Tasks (ordered)\n\n" + "\n".join(f"{e.get('id', '')}. {e.get('title', '')}" + (f" (after {', '.join(e['depends_on'])})" if e.get("depends_on") else "") + " - " + ", ".join(f"`{p}`" for p in dict.fromkeys([*(e.get("files") or []), *(e.get("tests") or [])])) for e in plan["tasks"]))
    if plan.get("risks"):
        parts.append("## Risks\n\n" + _bullets(plan["risks"]))
    parts.append("## Stop conditions\n\n" + _bullets(plan.get("stop_conditions") or []))
    return "\n\n".join(parts)

def kind_problem(verdict: Mapping) -> str | None:
    return None if verdict.get("kind") in KINDS else f"`kind` must be one of {', '.join(KINDS)}"

def spec_problem(verdict: Mapping) -> str | None:
    if verdict.get("kind") not in SPEC_KINDS:
        return f"outcome spec is only for kind {' or '.join(SPEC_KINDS)}; a {verdict.get('kind')!r} is planned or escalated"
    brief = verdict.get("spec") if isinstance(verdict.get("spec"), Mapping) else {}
    questions = [q for q in brief.get("questions") or [] if isinstance(q, str) and q.strip()]
    return None if (str(brief.get("why") or "").strip() and questions and str(brief.get("description") or "").strip()) else "`spec` needs `why`, at least one non-empty entry in `questions`, and a `description` for /speckit.specify"

def render_spec_brief(verdict: Mapping, review: Mapping | None = None) -> str:
    brief = verdict.get("spec") or {}
    body = f"{labels.SPEC_COMMENT_PREFIX} (kind: {verdict.get('kind')})\n\n## Why this needs a spec\n\n{str(brief.get('why')).strip()}\n\n## Open decisions\n\n{_bullets(str(q).strip() for q in brief.get('questions') or [] if str(q).strip())}\n\n## /speckit.specify\n\n{str(brief.get('description')).strip()}"
    return body + _review_section("Review", review) if review else body

def rejection_problem(verdict: Mapping) -> str | None:
    if verdict.get("ground") not in REJECTION_GROUNDS:
        return f"`ground` must be one of {', '.join(REJECTION_GROUNDS)} (got {verdict.get('ground')!r}). Demand, priority, effort, unmet dependencies and 'not a bug' are not grounds: plan the work (including prerequisites), or answer outcome human when it is larger than size m"
    return None if str(verdict.get("reason") or "").strip() else "`reason` must give the verified evidence for the ground"

def render_comment(plan: Mapping, kind: str, size: str, review: Mapping | None = None, sibling_overlaps: Mapping[int, Iterable[str]] | None = None) -> str:
    body = f"{labels.PLAN_COMMENT_PREFIX} (kind: {kind}, size: {size})\n\n{render_sections(plan)}"
    if sibling_overlaps:
        body += "\n\n## Overlaps (sequence these)\n\n" + _bullets(f"#{n}: " + ", ".join(f"`{p}`" for p in paths) for n, paths in sorted(sibling_overlaps.items()))
    return body + _review_section("Plan review", review) if review else body
