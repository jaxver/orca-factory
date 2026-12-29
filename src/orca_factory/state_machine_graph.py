"""Structural checks for an explicit state machine, taken from the real transition relation."""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Mapping

Edges = Mapping[str, Collection[str]]


def probe_edges(states: Iterable[str], allows: Callable[[str, str], bool]) -> dict[str, set[str]]:
    ordered = list(states)
    return {src: {dst for dst in ordered if dst != src and allows(src, dst)} for src in ordered}


def reachable(edges: Edges, sources: Iterable[str]) -> set[str]:
    seen, pending = set(), list(sources)
    while pending:
        if (state := pending.pop()) not in seen:
            seen.add(state)
            pending.extend(edges.get(state, ()))
    return seen


def _can_reach(edges: Edges, goals: Collection[str]) -> set[str]:
    reverse: dict[str, set[str]] = {}
    for src, dsts in edges.items():
        for dst in dsts:
            reverse.setdefault(dst, set()).add(src)
    return reachable(reverse, goals)


def find_violations(edges: Edges, *, states: Collection[str], initial: Collection[str], terminal: Collection[str], rest: Collection[str] = ()) -> list[str]:
    state_set, terminal_set, goals = set(states), set(terminal), set(terminal) | set(rest)
    problems = [
        *[f"edge source {src!r} is not a state" for src in edges if src not in state_set],
        *[f"edge {src!r} -> {dst!r} targets an unknown state" for src, dsts in edges.items() for dst in dsts if dst not in state_set],
        *[f"state {s!r} has no transition row" for s in sorted(state_set - set(edges))],
        *[f"declared state {s!r} is not a state" for s in sorted(set(initial) | goals) if s not in state_set],
        *[f"state {s!r} cannot be reached from {sorted(initial)}" for s in sorted(state_set - reachable(edges, initial))],
    ]
    absorbing = {s for s in state_set if not set(edges.get(s, ())) - {s}}
    problems.extend(f"terminal state {s!r} can still leave: {sorted(set(edges[s]) - {s})}" for s in sorted(terminal_set - absorbing))
    problems.extend(f"state {s!r} has no way out but is not declared terminal" for s in sorted(absorbing - terminal_set))
    if goals:
        problems.extend(f"state {s!r} cannot reach a terminal or rest state {sorted(goals)}" for s in sorted(state_set - _can_reach(edges, goals)))
    return problems


def edge_differences(left: Edges, right: Edges, *, left_name: str, right_name: str) -> list[str]:
    problems: list[str] = []
    for src in sorted(set(left) | set(right)):
        ld, rd = set(left.get(src, ())), set(right.get(src, ()))
        problems.extend(f"{src!r} -> {d!r} is allowed by {left_name} but not by {right_name}" for d in sorted(ld - rd))
        problems.extend(f"{src!r} -> {d!r} is allowed by {right_name} but not by {left_name}" for d in sorted(rd - ld))
    return problems
