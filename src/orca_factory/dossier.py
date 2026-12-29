"""Deterministic planning context for one backlog issue, built before any model runs."""

from __future__ import annotations

import math
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from orca_factory import config, github

DEFERRED = config.default_deferred_path()
MAX_CHARS, SECTION_CHARS, MUST_CITE_LIMIT, RELATED_LIMIT, MIN_SCORE, ADR_SCORE_CHARS, _WORKFLOW_RUN_LIMIT = 14000, 1200, 5, 4, 8.0, 2500, 8
_DF_ID, _DECISION_ID, _ADR_ID = re.compile(r"DF-\d{4}-\d{2}-\d{2}-\d{3}"), re.compile(r"\bD-\d{2,3}\b"), re.compile(r"\bADR-(\d{4})\b", re.IGNORECASE)
_SPEC_NO, _BACKTICKED, _FILE_REF = re.compile(r"\b[Ss]pec (\d{3})\b|specs/(\d{3})-"), re.compile(r"`([^`\s]+)`"), re.compile(r"[\w./-]+\.(?:md|py|cs|json|ya?ml)\b")
_EFFORT, _HEADING, _WORKFLOW_FILE = re.compile(r"\*\*Effort guess:\*\*\s*([SML])\b", re.IGNORECASE), re.compile(r"^#{2,4} (.+)$", re.MULTILINE), re.compile(r"[\w./-]*\.github/workflows/[\w.-]+\.ya?ml\b")
_WORD = re.compile(r"[a-z][a-z0-9_]{4,}")
_STOP = frozenset("about above after again against because before being below between could deferred effort feature features hypothesis issue likely needs other should since source status still their there these those through under until value which while would triage proposed problem potential captured converted risk ignored dependencies suggested during review".split())
Branch = tuple[str, str, str]

@dataclass(frozen=True)
class Dossier:
    text: str
    must_cite: tuple[tuple[str, str], ...] = ()
    perf: bool = False
    effort: str | None = None

@dataclass(frozen=True)
class _Section:
    token: str
    location: str
    text: str
    adr: bool = False
    spec: str | None = None
    scored_text = property(lambda self: self.text[:ADR_SCORE_CHARS] if self.adr else self.text)

def _git_out(root: Path, *args: str) -> str | None:
    run = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True, check=False, timeout=60)
    return run.stdout if run.returncode == 0 else None

def git_branches(root: Path) -> list[Branch]:
    out = _git_out(root, "for-each-ref", "--format=%(refname:short)\t%(committerdate:short)\t%(subject)", "refs/heads", "refs/remotes") or ""
    return [(n, d, s) for line in out.splitlines() for n, _, r in [line.partition("\t")] for d, _, s in [r.partition("\t")]]

def _ahead(root: Path, name: str) -> int:
    return int(out) if (out := (_git_out(root, "rev-list", "--count", f"origin/main..{name}") or "").strip()).isdigit() else -1

def branch_stat(root: Path, name: str) -> str:
    return "\n".join("    " + l for l in out.splitlines()[:14]) if (out := _git_out(root, "diff", "--stat", f"origin/main...{name}")) is not None else ""

def _keywords(text: str) -> set[str]:
    return {w for w in _WORD.findall(text.lower()) if w not in _STOP}

def _decision_sections(root: Path) -> list[_Section]:
    sections: list[_Section] = []
    for path in sorted(root.glob("specs/*/decisions.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        heads = list(_HEADING.finditer(text))
        for i, head in enumerate(heads):
            if match := _DECISION_ID.search(head.group(1)):
                end = heads[i + 1].start() if i + 1 < len(heads) else len(text)
                sections.append(_Section(match.group(0), f"{path.relative_to(root).as_posix()}: {head.group(1)}", text[head.start():end], spec=path.parent.name[:3]))
    for path in sorted(root.glob("docs/adr/[0-9][0-9][0-9][0-9]-*.md")):
        text = path.read_text(encoding="utf-8", errors="replace")
        sections.append(_Section(f"ADR-{path.name[:4]}", path.relative_to(root).as_posix(), text.split("\n---\n", 1)[-1].lstrip() if text.startswith("---") else text, adr=True))
    return sections

def _df_entry(root: Path, body: str) -> str:
    match, path = _DF_ID.search(body), root / DEFERRED
    if match is None or not path.is_file() or (start := (text := path.read_text(encoding="utf-8", errors="replace")).find(f"## {match.group(0)}:")) < 0:
        return ""
    end = text.find("\n## ", start + 1)
    lines = [l for l in text[start : end if end > 0 else len(text)].splitlines() if l.startswith(("**Status:**", "**Dependencies:**", "**Triage note:**", "**Why deferred:**"))]
    return f"{match.group(0)} (current entry in {DEFERRED.as_posix()}; newer than the issue body). These lines record why the idea was parked; queueing the issue lifted the deferral, so they are history and prerequisites to plan, not conditions to wait for.\n" + "\n".join(lines)

def workflow_names(root: Path, text: str) -> list[str]:
    names: list[str] = []
    for m in _WORKFLOW_FILE.finditer(text):
        if (name := Path(m.group(0)).name) not in names and (root / ".github" / "workflows" / name).is_file():
            names.append(name)
    return names[:2]

def _run_lines(workflow_runs: Callable[[str], list[dict]], root: Path, text: str) -> list[str]:
    lines: list[str] = []
    for name in workflow_names(root, text):
        try:
            runs = workflow_runs(name)
        except github.GhError as exc:
            print(f"run lookup for {name} unavailable ({exc}); planning without CI evidence", file=sys.stderr)
            continue
        lines.extend(f"- {name}: {r.get('createdAt', '?')} {r.get('event', '?')} {r.get('conclusion', '?')} run {r.get('databaseId', '?')}" for r in runs[:_WORKFLOW_RUN_LIMIT])
    return lines

def build(title: str, body: str, root: Path, *, branches: Callable[[Path], list[Branch]] = git_branches, ahead: Callable[[Path, str], int] = _ahead, stat: Callable[[Path, str], str] = branch_stat, workflow_runs: Callable[[str], list[dict]] | None = None) -> Dossier:
    text = f"{title}\n{body}"
    explicit = [m.group(0).upper() for m in _DECISION_ID.finditer(text)] + [f"ADR-{m.group(1)}" for m in _ADR_ID.finditer(text)]
    spec_numbers, words, sections = sorted({a or b for a, b in _SPEC_NO.findall(text)}), _keywords(text), _decision_sections(root)
    sets = [_keywords(s.scored_text) for s in sections]
    freq = Counter(w for f in sets for w in f)
    scored = sorted([(sum(math.log(len(sections) / freq[w]) for w in words & f), s) for s, f in zip(sections, sets)], key=lambda p: (p[1].token not in explicit, -p[0]))
    shown, must, hints, best_for = [], [], 0, {}
    for i, (_, s) in enumerate(scored):
        best_for.setdefault(s.token, i)
    for i, (score, s) in enumerate(scored):
        named = (s.token in explicit) and (s.adr or (s.spec in spec_numbers if spec_numbers else best_for[s.token] == i))
        required = named or (s.spec is not None and s.spec in spec_numbers and score >= MIN_SCORE and len(must) < MUST_CITE_LIMIT)
        if required:
            if s.token not in {t for t, _ in must}:
                must.append((s.token, s.location))
        elif score < MIN_SCORE or hints >= RELATED_LIMIT:
            continue
        else:
            hints += 1
        shown.append((score, s, required))
    blocks: list[str] = []
    if entry := _df_entry(root, body):
        blocks.append("## Deferred-features entry\n" + entry)
    if shown:
        blocks.append("## Prior decisions\n" + "\n\n".join(f"### {s.token} [{'MUST ADDRESS in plan.prior_art' if req else 'related (keyword overlap only)'}] {s.location} (overlap {sc:.0f})\n{s.text[:SECTION_CHARS].strip()}" for sc, s, req in shown))
    if spec_dirs := [d for n in spec_numbers for d in sorted(root.glob(f"specs/{n}-*")) if d.is_dir()]:
        blocks.append("## Spec directories\n" + "\n".join(f"- {d.relative_to(root).as_posix()}/: " + ", ".join(sorted(p.name for p in d.iterdir())) for d in spec_dirs))
    if refs := sorted({m for m in _FILE_REF.findall(text) if "/" in m}):
        blocks.append("## Files named by the issue\n" + "\n".join(f"- {r}: {'exists' if (root / r).exists() else 'NOT FOUND in the checkout'}" for r in refs))
    branch_names = {t for t in _BACKTICKED.findall(text) if "/" in t}
    if branch_lines := [f"- {n} ({d}): {subj}; {ahead(root, n)} commits ahead of origin/main\n{stat(root, n)}".rstrip() for n, d, subj in branches(root) if (short := n.removeprefix("origin/")) in branch_names or n in branch_names or any(f"/{sn}-" in f"/{short}" for sn in spec_numbers if short.startswith("spike/"))]:
        blocks.append("## Related branches (work already tried; inspect with git log/diff)\n" + "\n".join(branch_lines[:8]))
    if workflow_runs is not None and (run_lines := _run_lines(workflow_runs, root, text)):
        blocks.append("## Recent CI runs of workflows named by the issue (newest first; if they contradict the issue body, plan from these and say what changed since)\n" + "\n".join(run_lines))
    effort = _EFFORT.search(body)
    return Dossier("\n\n".join(blocks)[:MAX_CHARS], tuple(must), bool(re.search(r"\*\*Area:\*\*\s*performance", body, re.IGNORECASE)), effort.group(1).lower() if effort else None)
