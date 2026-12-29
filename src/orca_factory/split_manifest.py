"""Planner-authored split manifests and DAG materialization for factory issues."""

from __future__ import annotations

import heapq
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from orca_factory import labels

AUTO_SPLIT_KINDS = frozenset({"refactor", "debt", "chore", "bug"})
_VALID_SIZES = frozenset({"s", "m"})


@dataclass(frozen=True)
class SplitSlice:
    id: str
    title: str
    size: str
    body: str
    labels: tuple[str, ...] = ()
    depends_on: tuple[str, ...] = ()


@dataclass(frozen=True)
class SplitManifest:
    kind: str
    slices: tuple[SplitSlice, ...]
    open_questions: tuple[str, ...] = ()
    auto_applicable: bool = False


def _dedupe(items: tuple[str, ...] | list[str]) -> tuple[str, ...]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return tuple(result)


def _str_list(value: Any, field_name: str, errors: list[str]) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
        errors.append(f"{field_name} must be a list of strings")
        return ()
    return _dedupe([item.strip() for item in value if item.strip()])


def _kahn_sort(slices: tuple[SplitSlice, ...]) -> tuple[list[SplitSlice], list[str]]:
    index_by_id = {s.id: i for i, s in enumerate(slices)}
    indegree = [0] * len(slices)
    dependents: list[list[int]] = [[] for _ in slices]
    for i, s in enumerate(slices):
        for dep in _dedupe(s.depends_on):
            if dep in index_by_id and dep != s.id:
                dependents[index_by_id[dep]].append(i)
                indegree[i] += 1
    ready = [i for i, deg in enumerate(indegree) if deg == 0]
    heapq.heapify(ready)
    order: list[SplitSlice] = []
    while ready:
        idx = heapq.heappop(ready)
        order.append(slices[idx])
        for nxt in dependents[idx]:
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                heapq.heappush(ready, nxt)
    remaining = [slices[i].id for i, deg in enumerate(indegree) if deg > 0]
    return order, remaining


def validate_manifest(raw: Mapping[str, Any], *, kind: str) -> tuple[SplitManifest | None, list[str]]:
    if not isinstance(raw, Mapping):
        return None, ["manifest must be a mapping"]
    errors: list[str] = []
    raw_slices = raw.get("slices")
    if not isinstance(raw_slices, list) or len(raw_slices) < 2:
        errors.append("slices must be a list of at least 2 objects")
        return None, errors
    open_questions = _str_list(raw.get("open_questions"), "open_questions", errors)
    parsed: list[SplitSlice] = []
    seen_ids: set[str] = set()
    has_dup_or_bad_id = False
    for i, entry in enumerate(raw_slices):
        if not isinstance(entry, Mapping):
            errors.append(f"slices[{i}] must be a mapping")
            has_dup_or_bad_id = True
            continue
        raw_id = entry.get("id")
        slice_id = raw_id.strip() if isinstance(raw_id, str) else ""
        if not slice_id:
            errors.append(f"slices[{i}].id must be a non-empty string")
            has_dup_or_bad_id = True
        elif slice_id in seen_ids:
            errors.append(f"slices[{i}].id duplicates existing id {slice_id!r}")
            has_dup_or_bad_id = True
        else:
            seen_ids.add(slice_id)
        label = slice_id or f"slices[{i}]"
        raw_title = entry.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) else ""
        if not title:
            errors.append(f"slice {label!r} requires a non-empty title")
        raw_body = entry.get("body")
        body = raw_body.strip() if isinstance(raw_body, str) else ""
        if not body:
            errors.append(f"slice {label!r} requires a non-empty body")
        raw_size = entry.get("size")
        size = raw_size.strip() if isinstance(raw_size, str) else ""
        if size not in _VALID_SIZES:
            errors.append(f"slice {label!r} has invalid size {raw_size!r}; expected 's' or 'm'")
        slice_labels = _str_list(entry.get("labels"), f"slice {label!r}.labels", errors)
        depends_on = _str_list(entry.get("depends_on"), f"slice {label!r}.depends_on", errors)
        parsed.append(SplitSlice(id=slice_id, title=title, size=size, body=body, labels=slice_labels, depends_on=depends_on))
    if not has_dup_or_bad_id:
        for s in parsed:
            for dep in s.depends_on:
                if dep == s.id:
                    errors.append(f"slice {s.id!r} cannot depend on itself")
                elif dep not in seen_ids:
                    errors.append(f"slice {s.id!r} depends on unknown slice id {dep!r}")
        _, remaining = _kahn_sort(tuple(parsed))
        if remaining:
            errors.append(f"slices contain a dependency cycle involving: {', '.join(remaining)}")
    if errors:
        return None, errors
    auto_applicable = kind in AUTO_SPLIT_KINDS and not open_questions
    return SplitManifest(kind=kind, slices=tuple(parsed), open_questions=open_questions, auto_applicable=auto_applicable), []


def topological_order(manifest: SplitManifest) -> list[SplitSlice]:
    order, remaining = _kahn_sort(manifest.slices)
    if remaining:
        raise ValueError(f"split manifest contains a dependency cycle involving: {', '.join(remaining)}")
    return order


def _child_labels(s: SplitSlice) -> list[str]:
    result = [labels.QUEUED]
    for label in s.labels:
        cleaned = label.strip()
        if not cleaned or cleaned in labels.STATE_LABELS or cleaned in labels.SIZE_LABELS or cleaned in result:
            continue
        result.append(cleaned)
    return result


def _slice_key(parent_number: int, slice_id: str) -> str:
    return f"split-{parent_number}-{slice_id}"


def _child_body(s: SplitSlice, parent_number: int, created: Mapping[str, int]) -> str:
    body = s.body.rstrip()
    metadata: list[str] = []
    origin_line = f"Origin: split-from #{parent_number}"
    if origin_line not in body:
        metadata.append(origin_line)
    deps = _dedupe(s.depends_on)
    if deps:
        dep_line = "Depends on: " + ", ".join(f"#{created[dep]}" for dep in deps)
        if dep_line not in body:
            metadata.append(dep_line)
    metadata.append(f"<!-- signal-key: {_slice_key(parent_number, s.id)} -->")
    return f"{body}\n\n" + "\n".join(metadata)


def materialize_manifest(gh, parent_issue, manifest: SplitManifest) -> dict[str, int]:
    ordered = topological_order(manifest)
    created: dict[str, int] = {}
    for s in ordered:
        existing = gh.issues_with_key(_slice_key(parent_issue.number, s.id))
        if existing:
            created[s.id] = existing[0][0].number
            continue
        body = _child_body(s, parent_issue.number, created)
        child_labels = _child_labels(s)
        created[s.id] = gh.create_issue(s.title, body, child_labels)
    lines = [f"**Split manifest** ({manifest.kind}, {len(ordered)} slices):"]
    for s in ordered:
        issue_num = created[s.id]
        deps = _dedupe(s.depends_on)
        if deps:
            dep_chain = ", ".join(f"#{created[dep]}" for dep in deps)
            lines.append(f"- #{issue_num} ({s.id}, size:{s.size}): {s.title} — depends on {dep_chain}")
        else:
            lines.append(f"- #{issue_num} ({s.id}, size:{s.size}): {s.title}")
    gh.comment(parent_issue.number, "\n".join(lines))
    return created


def render_split_proposal(manifest: SplitManifest) -> str:
    ordered = topological_order(manifest)
    lines = [f"**Split proposal** (kind: `{manifest.kind}`, {len(ordered)} slices)", ""]
    for s in ordered:
        deps = _dedupe(s.depends_on)
        suffix = f" (depends on: {', '.join(f'`{d}`' for d in deps)})" if deps else ""
        lines.append(f"- `{s.id}` (size:{s.size}): {s.title}{suffix}")
    if not manifest.auto_applicable and manifest.open_questions:
        lines.extend(["", "**Open questions**"])
        lines.extend(f"- {q}" for q in manifest.open_questions)
    return "\n".join(lines)
